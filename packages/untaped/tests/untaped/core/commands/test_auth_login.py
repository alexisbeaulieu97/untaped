"""``untaped auth login|list|forget|status``: the credentials plugins declare."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, HttpUrl

from core_test_support.commands.support import compose, make_plugin, root_group, write_config
from untaped.sdk.errors import ConfigError
from untaped.sdk.health import NeedsSetup
from untaped.sdk.network import Credential, CredentialKey, TlsVerify
from untaped.sdk.network._credential_store import INDEX, CredentialRow, entry_for
from untaped.sdk.network._credential_store import rows as stored_rows
from untaped.sdk.network._token_store import TokenStore
from untaped.sdk.network.credentials import describe_key
from untaped.sdk.testing import CliInvoker, CliResult, MemoryCredentials, ScriptedTerminal

pytestmark = pytest.mark.usefixtures("_isolated_config")


class WizServer(CredentialKey):
    url: HttpUrl
    verify_tls: TlsVerify = True


class WizProfile(BaseModel):
    server: Annotated[WizServer | None, NeedsSetup] = None


class Vault(CredentialKey):
    vault_id: str


WIZ = make_plugin("wiz", settings=WizProfile, token=Credential(key=WizServer, env=("WIZ_TOKEN",)))
VLT = make_plugin("vlt", password=Credential(key=Vault))
TOKEN: Credential[WizServer] = WIZ.token  # type: ignore[attr-defined]
VAULT: Credential[Vault] = VLT.password  # type: ignore[attr-defined]
SERVER = "format_version: 2\nwiz: {server: {url: https://wiz.example.com}}\n"
KEY = WizServer(url=HttpUrl("https://wiz.example.com"))


def _auth(
    *args: str,
    input: str | None = None,
    backend: ScriptedTerminal | None = None,
) -> CliResult:
    app = root_group("auth", WIZ, VLT)
    return CliInvoker().invoke(
        app,
        list(args),
        input=input,
        prompt_backend=backend,
        interactive=backend is not None,
    )


def _secret(credential: Credential[Any], key: CredentialKey) -> str | None:
    found = credential.get(key)
    return None if found is None else found.get_secret_value()


def _json(result: CliResult) -> Any:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


@pytest.fixture(autouse=True)
def _composed(_isolated_config: Path) -> None:
    """``wiz`` and ``vlt`` composed, so their credentials know their plugin outside a command."""
    compose(WIZ, VLT)


@pytest.fixture
def _server(_isolated_config: Path) -> None:
    write_config(_isolated_config, SERVER)


# --- login ---------------------------------------------------------------------


@pytest.mark.usefixtures("_server")
def test_login_reads_the_token_from_stdin_for_this_runs_server(
    credentials: MemoryCredentials,
) -> None:
    row = _json(_auth("login", "wiz", "--format", "json", input="s3cret\n"))

    assert (row["plugin"], row["name"], row["action"]) == ("wiz", "token", "stored")
    assert row["key"] == "url=https://wiz.example.com"
    assert sorted(credentials.entries.values()) == ["s3cret"]
    assert _secret(TOKEN, KEY) == "s3cret"


@pytest.mark.usefixtures("_server")
def test_the_index_is_core_s_own_state_rows() -> None:
    from untaped.sdk import home

    _auth("login", "wiz", input="s3cret\n")
    [row] = stored_rows()

    assert INDEX.path() == home() / "plugins" / "untaped" / "state.yml"
    assert INDEX.path().is_file()
    assert not (home() / "state.yml").exists()
    assert row.plugin == "wiz"


def test_a_damaged_index_row_names_auth_forget_by_id() -> None:
    INDEX.put(CredentialRow(id="a" * 64, plugin="wiz", name="token", backend="memory"))
    text = INDEX.path().read_text().replace("backend: memory", "backend: nowhere")
    INDEX.path().write_text(text)

    result = _auth("list")

    assert result.exit_code == 4, result.output
    assert f"untaped auth forget --id {'a' * 64}" in result.stderr

    forgot = _auth("forget", "--id", "a" * 64, "--yes")

    assert forgot.exit_code == 0, forgot.output
    assert "forgot the damaged stored login" in forgot.stderr
    assert INDEX.keys() == []


@pytest.mark.usefixtures("_server")
def test_login_prompts_on_a_terminal(_isolated_config: Path) -> None:
    backend = ScriptedTerminal().types("typed")

    result = _auth("login", "wiz", backend=backend)

    assert result.exit_code == 0, result.output
    assert backend.asked == [("secret", "wiz token")]
    assert "stored the wiz token for url=https://wiz.example.com" in result.stderr
    assert "typed" not in result.output


@pytest.mark.usefixtures("_server")
@pytest.mark.parametrize("how", [(), ("--token-command", "printf tok")])
def test_login_ends_by_naming_how_to_check_the_token(how: tuple[str, ...]) -> None:
    """Nothing checks a token at login, so the success says which command does."""
    result = _auth("login", "wiz", *how, input="s3cret\n")

    assert result.exit_code == 0, result.output
    assert result.stderr.splitlines()[-1] == "hint: run `untaped doctor --online` to check it"


def test_the_check_login_names_reads_the_profile_this_run_picks(_isolated_config: Path) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\nprofiles: {lab: {wiz: {server: {url: https://wiz.example.com}}}}\n",
    )

    result = _auth("--profile", "lab", "login", "wiz", input="s3cret\n")

    assert result.exit_code == 0, result.output
    assert "hint: run `untaped --profile lab doctor --online` to check it" in result.stderr


@pytest.mark.usefixtures("_server")
@pytest.mark.parametrize(
    ("payload", "message"),
    [("", "no token received on stdin"), ("a\nb\n", "stdin should hold the token on one line")],
)
def test_login_refuses_empty_or_multiline_stdin(payload: str, message: str) -> None:
    result = _auth("login", "wiz", input=payload)

    assert result.exit_code == 1, result.output
    assert message in result.stderr
    assert stored_rows() == []


@pytest.mark.usefixtures("_server")
def test_login_with_a_command_files_it_and_names_what_it_outranks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UNTAPED_WIZ__TOKEN", "from-env")
    monkeypatch.setenv("WIZ_TOKEN", "plugin-env")

    result = _auth("login", "wiz", "--token-command", "printf tok")

    assert result.exit_code == 0, result.output
    [row] = stored_rows()
    assert (row.backend, row.argv) == ("command", ["printf", "tok"])
    assert "$UNTAPED_WIZ__TOKEN is set and wins over this login" in result.stderr
    assert "this login now wins over $WIZ_TOKEN" in result.stderr


@pytest.mark.usefixtures("_server")
@pytest.mark.parametrize(
    ("command", "message"),
    [("", "--token-command is empty"), ("'open", "is not a valid command line")],
)
def test_login_refuses_a_bad_token_command(command: str, message: str) -> None:
    result = _auth("login", "wiz", "--token-command", command)

    assert result.exit_code == 2, result.output
    assert message in result.stderr


@pytest.mark.usefixtures("_server")
def test_a_mistyped_token_command_keeps_the_stored_token(
    credentials: MemoryCredentials,
) -> None:
    """The program is looked up, never run: a login is not replaced by one that cannot read."""
    assert _auth("login", "wiz", input="s3cret\n").exit_code == 0

    result = _auth("login", "wiz", "--token-command", "no-such-untaped-program show work/wiz")

    assert result.exit_code == 2, result.output
    assert (
        "--token-command: the program 'no-such-untaped-program' is not found on PATH"
        in result.stderr
    )
    assert "show work/wiz" not in result.stderr
    assert [row.backend for row in stored_rows()] == ["memory"]
    assert sorted(credentials.entries.values()) == ["s3cret"]
    assert _secret(TOKEN, KEY) == "s3cret"


@pytest.mark.usefixtures("_server")
def test_a_token_command_is_not_run_at_login(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    program = tmp_path / "print-token"
    program.write_text(f"#!/bin/sh\ntouch {ran}\necho tok\n", encoding="utf-8")
    program.chmod(0o755)

    result = _auth("login", "wiz", "--token-command", str(program))

    assert result.exit_code == 0, result.output
    assert not ran.exists()
    assert "warning" not in result.stderr


@pytest.mark.usefixtures("_server")
def test_a_token_command_whose_program_does_not_exist_yet_is_stored_with_a_warning(
    tmp_path: Path,
) -> None:
    program = tmp_path / "later" / "print-token"

    result = _auth("login", "wiz", "--token-command", f"{program} work/wiz")

    assert result.exit_code == 0, result.output
    assert [row.argv for row in stored_rows()] == [[str(program), "work/wiz"]]
    assert (
        f"warning: --token-command: the program '{program}' does not exist, so the command "
        "cannot print a token until it does"
    ) in " ".join(result.stderr.split())


def test_login_before_setup_names_the_setup_step() -> None:
    result = _auth("login", "wiz", input="tok\n")

    assert result.exit_code == 4, result.output
    assert "wiz is not set up, so there is no server to file its token for" in result.stderr
    assert "(not set up)" not in result.stderr
    assert "setup plan --only wiz" in result.stderr


def test_login_before_setup_plans_the_profile_the_run_picks(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  work: {}\n")
    result = _auth("--profile", "work", "login", "wiz", input="tok\n")

    assert result.exit_code == 4, result.output
    # The bare plan is the base's, and its steps write there.
    assert "run `untaped --profile work setup plan --only wiz`" in result.stderr


@pytest.mark.usefixtures("_server")
def test_login_refuses_key_fields_the_settings_hold() -> None:
    result = _auth("login", "wiz", "--key", "url=https://other.example.com", input="tok\n")

    assert result.exit_code == 2, result.output
    assert "key comes from wiz's settings, not from --key" in result.stderr


def test_a_key_the_settings_do_not_hold_comes_from_options() -> None:
    row = _json(_auth("login", "vlt", "--key", "vault-id=prod", "--format", "json", input="pw\n"))

    assert row["key"] == "vault_id=prod"
    assert _secret(VAULT, Vault(vault_id="prod")) == "pw"


def test_a_missing_key_option_is_named() -> None:
    result = _auth("login", "vlt", input="pw\n")

    assert result.exit_code == 2, result.output
    assert "vlt password needs --key vault-id=" in result.stderr


def test_a_key_option_without_a_value_is_refused() -> None:
    result = _auth("login", "vlt", "--key", "vault-id", input="pw\n")

    assert result.exit_code == 2, result.output
    assert "--key takes FIELD=VALUE, not 'vault-id'" in result.stderr


def test_a_key_field_given_twice_is_refused() -> None:
    result = _auth("login", "vlt", "--key", "vault-id=a", "--key", "vault_id=b", input="pw\n")

    assert result.exit_code == 2, result.output
    assert "--key names vault_id more than once" in result.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("login", "nope"), "nope declares no credential; plugins that do: vlt, wiz"),
        (("login", "wzi"), "wzi declares no credential; did you mean 'wiz'? plugins that do: vlt"),
        (("login", "vl"), "vl declares no credential; did you mean 'vlt'? plugins that do: vlt"),
        (("login", "wiz", "other"), "wiz has no credential 'other'; it declares: token"),
        (("login",), "name a plugin when not at a terminal; choices: vlt password, wiz"),
    ],
)
def test_login_off_a_terminal_needs_a_declared_credential(
    args: tuple[str, ...], message: str
) -> None:
    result = _auth(*args, input="tok\n")

    assert result.exit_code == 2, result.output
    assert message in result.stderr


@pytest.mark.usefixtures("_server")
def test_login_without_a_plugin_offers_a_menu_on_a_terminal() -> None:
    backend = ScriptedTerminal().types("picked").selects(TOKEN)

    result = _auth("login", backend=backend)

    assert result.exit_code == 0, result.output
    assert [method for method, _ in backend.asked] == ["select", "secret"]
    assert _secret(TOKEN, KEY) == "picked"


def test_no_declared_credential_is_a_usage_error() -> None:
    result = CliInvoker().invoke(root_group("auth", make_plugin("bare")), ["login"], input="t\n")

    assert result.exit_code == 2, result.output
    assert "no installed plugin declares a credential" in result.stderr


# --- list ----------------------------------------------------------------------


@pytest.mark.usefixtures("_server")
def test_list_shows_each_stored_row_and_never_a_secret() -> None:
    TOKEN.store(KEY, token="s3cret")
    VAULT.store(Vault(vault_id="prod"), command=["printf", "pw"])

    result = _auth("list", "--format", "json")

    listed = _json(result)
    assert [(row["plugin"], row["backend"]) for row in listed] == [
        ("wiz", "memory"),
        ("vlt", "command"),
    ]
    assert listed[1]["where"] == "command: printf …"
    assert "s3cret" not in result.output


def test_an_empty_list_says_so_and_names_the_login_command() -> None:
    result = _auth("list")
    as_json = _auth("list", "--format", "json")

    assert result.exit_code == 0, result.output
    assert result.stderr == ("No stored logins yet. Store one with `untaped auth login PLUGIN`.\n")
    assert (json.loads(as_json.stdout), as_json.stderr) == ([], "")


# --- forget --------------------------------------------------------------------


@pytest.mark.usefixtures("_server")
def test_forget_deletes_the_row_and_its_entry(credentials: MemoryCredentials) -> None:
    TOKEN.store(KEY, token="s3cret")

    row = _json(_auth("forget", "wiz", "--yes", "--format", "json"))

    assert row["action"] == "deleted"
    assert stored_rows() == []
    assert credentials.entries == {}


@pytest.mark.usefixtures("_server")
def test_forgetting_a_stored_entry_says_it_was_deleted() -> None:
    TOKEN.store(KEY, token="s3cret")

    result = _auth("forget", "wiz", "--yes")

    assert "forgot wiz token (" in result.stderr
    assert ") and deleted " in result.stderr


@pytest.mark.usefixtures("_server")
def test_forgetting_a_command_says_it_is_no_longer_run_not_deleted() -> None:
    _auth("login", "wiz", "--token-command", "printf tok")

    result = _auth("forget", "wiz", "--yes")

    assert result.exit_code == 0, result.output
    assert stored_rows() == []
    assert "untaped no longer runs `printf …` for it" in result.stderr
    assert "deleted" not in result.stderr


@pytest.mark.usefixtures("_server")
def test_forget_dry_run_changes_nothing() -> None:
    TOKEN.store(KEY, token="s3cret")

    row = _json(_auth("forget", "wiz", "--dry-run", "--format", "json"))

    assert row["action"] == "planned"
    assert len(stored_rows()) == 1


@pytest.mark.usefixtures("_server")
def test_forget_with_nothing_stored_is_unchanged() -> None:
    result = _auth("forget", "wiz", "--yes", "--format", "json")

    row = _json(result)
    assert row["action"] == "unchanged"
    assert "no stored wiz token for url=https://wiz.example.com" in result.stderr


class _Menu(ScriptedTerminal):
    """A scripted terminal that also keeps what each menu offered."""

    def __init__(self) -> None:
        super().__init__()
        self.offered: list[tuple[list[str], Any]] = []

    def select(self, message: str, choices: Any, *, default: Any, search: bool) -> Any:
        self.offered.append(([each.label for each in choices], default))
        return super().select(message, choices, default=default, search=search)


@pytest.mark.usefixtures("_server")
def test_forget_without_a_plugin_lists_the_stored_logins(credentials: MemoryCredentials) -> None:
    """What there is to forget, as ``auth list`` shows it: not what this run could log in to."""
    TOKEN.store(KEY, token="s3cret")
    VAULT.store(Vault(vault_id="old"), token="pw")  # no profile names it
    used, other = stored_rows()
    backend = _Menu().selects(other).answers(True)

    result = _auth("forget", "--format", "json", backend=backend)

    assert backend.asked[0] == ("select", "Forget which stored login?")
    [(labels, default)] = backend.offered
    assert labels == [
        f"{used.short}  wiz token (used by this run)  url=https://wiz.example.com",
        f"{other.short}  vlt password  vault_id=old",
    ]
    assert default == used, "the cursor starts on what this run uses"
    row = _json(result)
    assert (row["id"], row["key"], row["action"]) == (other.short, "vault_id=old", "deleted")
    assert stored_rows() == [used]


def test_forget_without_a_plugin_and_nothing_stored_says_so() -> None:
    backend = _Menu()

    result = _auth("forget", backend=backend)

    assert result.exit_code == 0, result.output
    assert backend.asked == [], "no menu of logins that do not exist"
    assert result.stderr.strip() == "no stored logins"
    assert result.stdout == ""


def test_forget_by_id_reaches_a_row_no_profile_names() -> None:
    VAULT.store(Vault(vault_id="old"), token="pw")
    [stored] = stored_rows()

    row = _json(_auth("forget", "--id", stored.short, "--yes", "--format", "json"))

    assert (row["key"], row["action"]) == ("vault_id=old", "deleted")
    assert stored_rows() == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--id", "ffff"), "no stored login has id 'ffff'"),
        (("wiz", "--id", "ab"), "--id names the stored login on its own"),
        ((), "name a plugin or --id when not at a terminal"),
    ],
)
def test_forget_refuses_what_it_cannot_name(args: tuple[str, ...], message: str) -> None:
    result = _auth("forget", *args, "--yes")

    assert result.exit_code == 2, result.output
    assert message in result.stderr


def test_an_id_prefix_matching_several_rows_is_refused() -> None:
    for each in ("a", "b", "c", "d", "e", "f", "g", "h"):
        VAULT.store(Vault(vault_id=each), token="pw")
    ids = [row.id for row in stored_rows()]
    shared = next(
        prefix
        for prefix in "0123456789abcdef"
        if sum(ident.startswith(prefix) for ident in ids) > 1
    )

    result = _auth("forget", "--id", shared, "--yes")

    assert result.exit_code == 2, result.output
    assert f"id {shared!r} matches several stored logins" in result.stderr


# --- status --------------------------------------------------------------------


@pytest.mark.usefixtures("_server")
def test_status_names_the_answering_source_for_this_run() -> None:
    TOKEN.store(KEY, token="s3cret")

    result = _auth("status", "--format", "json")

    rows = {row["section"]: row for row in _json(result)}
    assert rows["wiz"]["key"] == "url=https://wiz.example.com"
    assert rows["wiz"]["source"].startswith("stored ")
    assert rows["wiz"]["id"]
    assert (rows["vlt"]["key"], rows["vlt"]["source"]) == ("key given on the command line", "none")
    assert "password stores usable here:" in result.stderr
    assert "s3cret" not in result.output


@pytest.mark.usefixtures("_server")
def test_status_under_a_pick_the_home_does_not_define_exits_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As every command that reads settings does, instead of one error per table cell."""
    monkeypatch.setenv("UNTAPED_PROFILE", "gone")

    result = _auth("status", "--format", "json")

    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "profile not found: 'gone'" in result.stderr


def test_status_before_setup_says_so() -> None:
    rows = {row["section"]: row for row in _json(_auth("status", "--format", "json"))}

    assert (rows["wiz"]["key"], rows["wiz"]["source"]) == ("not set up", "none")


@pytest.mark.usefixtures("_server")
def test_login_tests_the_store_before_asking_for_the_token(
    monkeypatch: pytest.MonkeyPatch,
    credentials: MemoryCredentials,
) -> None:
    def broken() -> None:
        raise ConfigError("pass cannot decrypt", hint="unlock gpg")

    monkeypatch.setattr(credentials, "preflight", broken)
    backend = ScriptedTerminal().types("never")

    result = _auth("login", "wiz", backend=backend)

    assert result.exit_code == 4, result.output
    assert "pass cannot decrypt" in result.stderr
    assert backend.asked == []


@pytest.mark.usefixtures("_server")
def test_logging_in_again_into_another_entry_deletes_the_replaced_one(
    credentials: MemoryCredentials,
) -> None:
    memory = credentials
    TOKEN.store(KEY, token="first")
    [row] = stored_rows()
    elsewhere = f"{row.entry}-elsewhere"  # still named as this home names its entries
    memory.entries[elsewhere] = memory.entries.pop(row.entry or "")
    INDEX.put(row.model_copy(update={"entry": elsewhere}))

    TOKEN.store(KEY, token="second")

    assert elsewhere not in memory.entries
    assert sorted(memory.entries.values()) == ["second"]


class Hub(CredentialKey):
    url: HttpUrl = HttpUrl("https://api.hub.example.com")
    verify_tls: TlsVerify = True


def test_a_defaulted_url_is_still_named() -> None:
    hub = Credential(key=Hub)._spelled_as("hub", "token")
    hub.store(Hub(), token="t")

    assert describe_key(Hub()) == "url=https://api.hub.example.com"
    [row] = stored_rows()
    assert row.key == {}, "the id leaves defaults out, so adding one keeps every login"
    listed = _json(_auth("list", "--format", "json"))
    assert listed[0]["key"] == "url=https://api.hub.example.com"


@pytest.mark.usefixtures("_server")
def test_a_replaced_entry_that_cannot_be_deleted_only_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def locked(self: TokenStore, entry: str) -> None:
        raise ConfigError("the keychain is locked")

    monkeypatch.setattr(TokenStore, "delete", locked)
    monkeypatch.setattr(TokenStore, "gone", lambda self, entry: False)
    old = f"{entry_for(TOKEN, TOKEN.id(KEY))}-old"
    INDEX.put(
        CredentialRow(id=TOKEN.id(KEY), plugin="wiz", name="token", backend="pass", entry=old)
    )

    result = _auth("login", "wiz", input="new\n")

    assert result.exit_code == 0, result.output
    assert "the replaced entry pass" in result.stderr
    assert "the keychain is locked" in result.stderr
    assert _secret(TOKEN, KEY) == "new"
