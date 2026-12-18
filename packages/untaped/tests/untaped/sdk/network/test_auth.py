"""Running a token command: once per process, lazily, never showing its output or arguments."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import BaseModel

from untaped.runtime.settings import HttpSettings
from untaped.sdk.errors import ConfigError
from untaped.sdk.network.auth import CommandToken, clear_token_cache, forget_token_command
from untaped.sdk.network.http import connected_client


def _printer(text: str, *, log: Path | None = None, code: int = 0) -> list[str]:
    """Argv for a command that prints ``text`` (and appends to ``log``)."""
    script = f"print({text!r})"
    if log is not None:
        script = f"open({str(log)!r}, 'a').write('x'); " + script
    if code:
        script += f"; raise SystemExit({code})"
    return [sys.executable, "-c", script]


class _Demo(BaseModel):
    """The ``demo`` section's settings: nothing a client reads."""


def _token(argv: list[str]) -> CommandToken:
    return CommandToken(argv, setting="the demo token")


def test_a_command_runs_once_and_only_when_read(tmp_path: Path) -> None:
    log = tmp_path / "runs"
    token = _token(_printer("  from-cmd\n", log=log))
    assert repr(token) == "CommandToken('**********')"
    assert not log.exists(), "the command must not run until the token is read"
    assert token.get_secret_value() == "from-cmd"
    assert _token(_printer("  from-cmd\n", log=log)).get_secret_value() == "from-cmd"
    assert log.read_text() == "x"


def test_forgetting_a_command_runs_it_again_and_leaves_the_others_cached(tmp_path: Path) -> None:
    log, other_log = tmp_path / "runs", tmp_path / "other"
    argv, other = _printer("tok", log=log), _printer("tok", log=other_log)

    def read(command: list[str]) -> str:
        return _token(command).get_secret_value()

    read(argv), read(other), read(argv)
    assert (log.read_text(), other_log.read_text()) == ("x", "x")  # cached

    forget_token_command(argv)
    read(argv), read(other)

    assert (log.read_text(), other_log.read_text()) == ("xx", "x")
    forget_token_command(["never", "run"])  # an unknown command is nothing to forget


def test_failing_command_names_program_and_status_but_not_output() -> None:
    token = _token(_printer("s3cr3t-output", code=3))
    with pytest.raises(ConfigError) as caught:
        token.get_secret_value()
    message = str(caught.value)
    assert "the demo token" in message
    assert "exited with status 3" in message
    assert "s3cr3t-output" not in message
    assert "print" not in message, "arguments may carry secrets and are never shown"


def test_missing_program_and_empty_output_are_config_errors() -> None:
    with pytest.raises(ConfigError, match="not found on PATH"):
        _token(["untaped-no-such-program"]).get_secret_value()
    with pytest.raises(ConfigError, match="printed no token"):
        _token(_printer("")).get_secret_value()


def test_a_program_given_as_a_path_to_nothing_does_not_exist() -> None:
    """Only a bare name is looked up on ``PATH``; a path names the program itself."""
    with pytest.raises(ConfigError) as caught:
        _token(["/nonexistent/untaped-print-token"]).get_secret_value()

    assert str(caught.value).endswith("'/nonexistent/untaped-print-token' does not exist")


@respx.mock
def test_command_token_becomes_the_bearer_header() -> None:
    route = respx.get("https://api.example.com/user").mock(return_value=httpx.Response(200))
    with connected_client(
        _Demo(),
        section="demo",
        base_url="https://api.example.com",
        bearer=_token(_printer("cmd-token")),
        http=HttpSettings(),
    ) as client:
        client.get("/user")
    assert route.calls.last.request.headers["Authorization"] == "Bearer cmd-token"


class _Stream:
    def __init__(self, *, tty: bool, closed: bool = False) -> None:
        self._tty = tty
        self._closed = closed

    def isatty(self) -> bool:
        if self._closed:
            raise ValueError("I/O operation on closed file")
        return self._tty


def _terminal(monkeypatch: pytest.MonkeyPatch, *, stdin: bool, stderr: bool) -> None:
    monkeypatch.setattr(sys, "stdin", _Stream(tty=stdin))
    monkeypatch.setattr(sys, "stderr", _Stream(tty=stderr))


def _locked_pass(tmp_path: Path, *args: str) -> list[str]:
    """Argv for a ``pass show`` whose gpg key is locked: it asks for the passphrase.

    Asked with ``--pinentry-mode=error`` (in ``PASSWORD_STORE_GPG_OPTS``, as
    ``pass`` hands it to gpg), it fails as gpg does; asked otherwise, the
    prompt "is answered" and the token prints. The options it saw go to a log.
    """
    program = tmp_path / "pass"
    log = tmp_path / "gpg-opts.log"
    program.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "opts = os.environ.get('PASSWORD_STORE_GPG_OPTS', '')\n"
        f"open({str(log)!r}, 'a').write(opts + '\\n')\n"
        f"open({str(tmp_path / 'locale.log')!r}, 'a').write(os.environ.get('LC_ALL', '') + '\\n')\n"
        "if '--pinentry-mode=error' in opts.split():\n"
        "    print('gpg: public key decryption failed: No pinentry', file=sys.stderr)\n"
        "    print('gpg: decryption failed: No pinentry', file=sys.stderr)\n"
        "    raise SystemExit(2)\n"
        "print('unlocked-token')\n"
    )
    program.chmod(0o755)
    return [str(program), *(args or ("show", "untaped/default/demo"))]


@pytest.fixture
def _no_gpg_conf(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GNUPGHOME", str(tmp_path / "gnupg"))
    monkeypatch.delenv("PASSWORD_STORE_GPG_OPTS", raising=False)


def _read(argv: list[str]) -> str:
    return CommandToken(argv, setting="the demo token").get_secret_value()


@pytest.mark.usefixtures("_no_gpg_conf")
def test_a_locked_pass_store_fails_fast_when_nobody_is_at_a_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # An agent captures stdin and stderr, yet gpg-agent would draw its pinentry
    # on the GPG_TTY the agent inherited: the user's own screen, under the agent.
    _terminal(monkeypatch, stdin=False, stderr=False)
    monkeypatch.setenv("PASSWORD_STORE_GPG_OPTS", "--armor")
    with pytest.raises(ConfigError) as caught:
        _read(_locked_pass(tmp_path))
    error = caught.value
    assert error.category == "unavailable"
    assert "locked" in str(error)
    assert "without a terminal" in str(error)
    assert error.hint is not None
    assert "pass show untaped/default/demo > /dev/null" in error.hint
    assert (tmp_path / "gpg-opts.log").read_text() == "--armor --pinentry-mode=error\n"
    assert (tmp_path / "locale.log").read_text() == "C\n", "gpg's 'No pinentry' read in English"


@pytest.mark.usefixtures("_no_gpg_conf")
def test_another_token_command_keeps_the_users_locale_without_a_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _terminal(monkeypatch, stdin=False, stderr=False)
    monkeypatch.setenv("LC_ALL", "fr_CA.UTF-8")
    script = "import os; print(os.environ['LC_ALL'], os.environ['PASSWORD_STORE_GPG_OPTS'])"
    assert _read([sys.executable, "-c", script]) == "fr_CA.UTF-8 --pinentry-mode=error"


@pytest.mark.usefixtures("_no_gpg_conf")
@pytest.mark.parametrize(("stdin", "stderr"), [(True, True), (False, True), (True, False)])
def test_a_locked_pass_store_still_prompts_with_someone_at_a_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdin: bool, stderr: bool
) -> None:
    # Piped stdin with stderr on the terminal is a person's pipeline.
    _terminal(monkeypatch, stdin=stdin, stderr=stderr)
    assert _read(_locked_pass(tmp_path)) == "unlocked-token"
    assert (tmp_path / "gpg-opts.log").read_text() == "\n"


@pytest.mark.usefixtures("_no_gpg_conf")
def test_a_pinentry_mode_the_user_chose_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # cron with a passphrase file: untaped must not override it.
    _terminal(monkeypatch, stdin=False, stderr=False)
    monkeypatch.setenv("PASSWORD_STORE_GPG_OPTS", "--pinentry-mode=loopback --passphrase-file=f")
    assert _read(_locked_pass(tmp_path)) == "unlocked-token"
    gpg_conf = tmp_path / "gnupg" / "gpg.conf"
    gpg_conf.parent.mkdir()
    gpg_conf.write_bytes(b"# headless \xff\npinentry-mode loopback\n")
    monkeypatch.delenv("PASSWORD_STORE_GPG_OPTS")
    clear_token_cache()
    assert _read(_locked_pass(tmp_path)) == "unlocked-token"
    assert (tmp_path / "gpg-opts.log").read_text() == (
        "--pinentry-mode=loopback --passphrase-file=f\n\n"
    )


@pytest.mark.usefixtures("_no_gpg_conf")
def test_a_locked_custom_pass_command_names_no_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A closed stdin is no terminal either.
    monkeypatch.setattr(sys, "stdin", _Stream(tty=True, closed=True))
    monkeypatch.setattr(sys, "stderr", _Stream(tty=False))
    with pytest.raises(ConfigError) as caught:
        _read(_locked_pass(tmp_path, "show", "--clip", "work/s3cr3t-name"))
    assert caught.value.hint is not None
    assert "by running the same command" in caught.value.hint
    assert "s3cr3t-name" not in f"{caught.value} {caught.value.hint}"


@pytest.mark.usefixtures("_no_gpg_conf")
def test_the_unlock_command_quotes_an_entry_name_for_the_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _terminal(monkeypatch, stdin=False, stderr=False)
    with pytest.raises(ConfigError) as caught:
        _read(_locked_pass(tmp_path, "show", "work/my token"))
    assert caught.value.hint is not None
    assert "`pass show 'work/my token' > /dev/null`" in caught.value.hint
