"""The password stores on this machine that keep credentials outside ``config.yml``.

A secret goes to one of three stores **on stdin** (never in argv) and is
read back before anything names it (:mod:`untaped.sdk.network._credential_store`
files the row). Stores, in the order they are tried:

- ``security``: the macOS login keychain;
- ``secret-tool``: a Secret Service (GNOME Keyring, KWallet), detected by
  a probe lookup rather than by ``DBUS_SESSION_BUS_ADDRESS``, which is often
  set with no service behind it (WSL2, SSH);
- ``pass``: the GPG password store, which works headless with gpg-agent.

Every entry is filed under the ``untaped`` service. Their stdout is never shown, nor
is ``security``'s stderr (its ``-i`` input carries the token): a failure is
reported by program and exit status, plus the fix for the causes worth
naming (a locked keychain, a timeout on an unseen unlock prompt). The other
tools explain their own failures on stderr, which never sees the token.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from untaped.sdk.errors import ConfigError
from untaped.sdk.network.auth import (
    PASS_GPG_HINT,
    command_failure,
    command_folder,
    find_program,
    first_stderr_line,
    gpg_hint,
    locked_store_error,
    locked_without_terminal,
    pass_gpg_env,
    pass_gpg_options,
    run_command,
)

StoreName = Literal["security", "secret-tool", "pass"]
"""A store ``auth login --store`` accepts."""

SERVICE = "untaped"
_PROBE_TIMEOUT_SECONDS = 5.0
_ROUND_TRIP_SECONDS = 60.0
_OWN_COMMAND_HINT = "if `pass` itself works for you, log in with --token-command and your own"
_PREFLIGHT_HINT_SUFFIX = f"; {_OWN_COMMAND_HINT} command"
_LOCKED = "User interaction is not allowed"
_SECURITY_NOT_FOUND = 44


@dataclass(frozen=True)
class TokenStore:
    """One store: how to write, read and delete an entry."""

    name: StoreName

    def read_argv(self, entry: str) -> list[str]:
        """The command that prints the entry's token."""
        if self.name == "security":
            return ["security", "find-generic-password", "-s", SERVICE, "-a", entry, "-w"]
        if self.name == "secret-tool":
            return ["secret-tool", "lookup", "service", SERVICE, "account", entry]
        return ["pass", "show", f"{SERVICE}/{entry}"]

    def describe(self, entry: str) -> str:
        """Where the entry lives, for messages (never the token)."""
        if self.name == "pass":
            return f"pass ({SERVICE}/{entry})"
        return f"{self.name} ({SERVICE} {entry})"

    def save(self, entry: str, token: str, *, label: str | None = None) -> None:
        """Write (or overwrite) the entry, then check it reads back as ``token``.

        ``label`` is how the store lists it (``github token url=…``; macOS
        ``security`` and ``secret-tool`` show one), the entry name by default.
        """
        shown = label or f"{SERVICE} {entry}"
        if self.name == "security":
            # `security -i` reads commands from stdin; the token goes as hex
            # (`-X`) so no character in it can break security's own parser.
            line = (
                f'add-generic-password -U -s {SERVICE} -a "{entry}" -l {_quoted(shown)} '
                f"-X {token.encode().hex()}\n"
            )
            _run(["security", "-i"], stdin=line)
        elif self.name == "secret-tool":
            argv = ["secret-tool", "store", f"--label={shown}"]
            _run([*argv, "service", SERVICE, "account", entry], stdin=token)
        else:
            argv = ["pass", "insert", "--multiline", "--force", f"{SERVICE}/{entry}"]
            _run(argv, stdin=f"{token}\n")
        # A fresh run, never the per-process token command cache, so a failed
        # store cannot hide behind an earlier read.
        if _run(self.read_argv(entry)).stdout.strip() != token:
            raise ConfigError(
                f"{self.name}: the token did not read back from {entry}, which may now hold a "
                "bad value; nothing was filed, so store the token again"
            )

    def gone(self, entry: str) -> bool:
        """Whether the store itself reports the entry missing.

        Only the store's own not-found signal counts, never an exit code an
        unreachable store shares: ``security`` exits 44, ``secret-tool``
        exits 1 with nothing on stderr, and ``pass`` has no ``.gpg`` file.
        """
        if self.name == "pass":
            return not (_password_store() / SERVICE / f"{entry}.gpg").is_file()
        completed = _run(self.read_argv(entry), check=False, capture_stderr=True)
        if self.name == "security":
            return completed.returncode == _SECURITY_NOT_FOUND
        return completed.returncode == 1 and not completed.stderr.strip()

    def delete_argv(self, entry: str) -> list[str]:
        """The command that removes the entry."""
        if self.name == "security":
            return ["security", "delete-generic-password", "-s", SERVICE, "-a", entry]
        if self.name == "secret-tool":
            return ["secret-tool", "clear", "service", SERVICE, "account", entry]
        return ["pass", "rm", "--force", f"{SERVICE}/{entry}"]

    def delete(self, entry: str) -> None:
        """Remove the entry."""
        _run(self.delete_argv(entry))

    def preflight(self) -> None:
        """Run the operation the store will need, on a throwaway value, or raise.

        ``usable`` only looks (a key exists, the service answers); this really
        encrypts and decrypts, or stores and reads back, so a missing pinentry
        or a locked keyring stops ``auth login`` and ``setup`` before any
        token is asked for. ``security`` has its own locked-keychain
        message and needs none. It may prompt for an unlock, so ``doctor``
        never calls it.
        """
        if self.name == "pass":
            _gpg_round_trip()
        elif self.name == "secret-tool":
            key = ["service", f"{SERVICE}-preflight", "account", "preflight"]
            try:
                _run(["secret-tool", "store", f"--label={SERVICE} preflight", *key], stdin="probe")
                found = _run(["secret-tool", "lookup", *key]).stdout.strip()
            finally:
                cleared = _run(["secret-tool", "clear", *key], check=False).returncode == 0
            if not cleared:
                raise ConfigError(
                    "secret-tool: could not remove its test entry; run "
                    "`secret-tool clear service untaped-preflight account preflight`",
                    category="unavailable",
                )
            if found != "probe":
                raise ConfigError(
                    "secret-tool: a test value did not read back; unlock the keyring and retry",
                    category="unavailable",
                )

    def usable(self) -> bool:
        """Whether this store works on this machine right now."""
        if self.name == "pass":
            return pass_problem() is None
        if find_program(self.name) is None:
            return False
        if self.name == "security":
            return _is_macos()
        # A missing item exits 1 silently; no Secret Service prints an error
        # (and may exit 1 too), so stderr decides.
        probe = ["secret-tool", "lookup", "service", f"{SERVICE}-probe", "account", "probe"]
        completed = _probe(probe)
        if completed is None:
            return False
        return completed.returncode in (0, 1) and not completed.stderr.strip()


STORES: tuple[TokenStore, ...] = (
    TokenStore("security"),
    TokenStore("secret-tool"),
    TokenStore("pass"),
)


def pass_trouble(*, probe_key: bool = True) -> tuple[str, str] | None:
    """What stops ``pass`` storing tokens here and the step that fixes it, or ``None``.

    The step is empty when untaped knows none. The store must be
    initialised and, with ``probe_key``, gpg must hold a secret key for one
    of its recipients. The probe lists keys without decrypting (never a
    prompt), but gpg may create ``~/.gnupg`` and start gpg-agent, so a
    check that calls this is not literally side-effect free. A missing
    pinentry or agent shows only on a real decrypt, which
    :data:`PASS_GPG_HINT` covers.
    """
    if find_program("pass") is None:
        return "pass is not installed", ""
    recipients = _gpg_recipients()
    if not recipients:
        return "pass is installed but not initialised", "run `pass init <gpg-id>`"
    if not probe_key:
        return None
    if find_program("gpg") is None and find_program("gpg2") is None:
        return "gpg is not installed", ""
    for recipient in recipients:
        completed = _probe(_gpg("--list-secret-keys", "--", recipient))
        if completed is None:
            return f"gpg did not answer within {_PROBE_TIMEOUT_SECONDS:g}s", "check gpg-agent"
        if completed.returncode == 0:
            return None
    return (
        f"gpg holds no secret key for the password store's recipient ({', '.join(recipients)})",
        "import it with `gpg --import`, or run `pass init <gpg-id>` with a key you hold",
    )


def pass_problem(*, probe_key: bool = True) -> str | None:
    """:func:`pass_trouble` as one sentence, the fix after the fact, or ``None``."""
    found = pass_trouble(probe_key=probe_key)
    return None if found is None else "; ".join(part for part in found if part)


def _gpg(*args: str) -> list[str]:
    """A gpg command line built the way ``pass`` builds its own (see its ``GPG_OPTS``)."""
    program = "gpg2" if find_program("gpg2") else "gpg"
    options = pass_gpg_options()  # as pass gets them
    fixed = [
        "--quiet",
        "--yes",
        "--compress-algo=none",
        "--no-encrypt-to",
        "--batch",
        "--use-agent",
    ]
    return [program, *options, *fixed, *args]


def _gpg_round_trip() -> None:
    """Encrypt then decrypt a throwaway string to the store's recipients, as ``pass`` would."""
    recipients = [arg for ident in _gpg_recipients() for arg in ("-r", ident)]
    steps = (
        ("encrypt", _gpg("--auto-key-locate", "local", "-e", *recipients)),
        ("decrypt", _gpg("-d")),
    )
    data = b"untaped-preflight"
    for step, argv in steps:
        try:
            completed = subprocess.run(
                argv,
                input=data,
                capture_output=True,
                timeout=_ROUND_TRIP_SECONDS,
                check=False,
                env=pass_gpg_env(),
                cwd=command_folder(),
            )
        except subprocess.TimeoutExpired:
            raise ConfigError(
                f"gpg {step} timed out after {_ROUND_TRIP_SECONDS:g}s; a passphrase prompt may "
                "still be open (stop it with `gpgconf --kill gpg-agent`)",
                category="unavailable",
                hint=f"{_OWN_COMMAND_HINT} command",
            ) from None
        except OSError as exc:
            raise ConfigError(f"gpg could not run: {exc.strerror}") from None
        if completed.returncode != 0:
            stderr = completed.stderr.decode(errors="replace")
            # Only decrypting needs the passphrase.
            if step == "decrypt" and locked_without_terminal(stderr):
                unlock = f"echo test | gpg -e {shlex.join(recipients)} | gpg -d > /dev/null"
                raise locked_store_error(f"gpg {step} for the pass store", unlock=unlock)
            quote = first_stderr_line(stderr)
            raise ConfigError(
                f"gpg {step} failed for the pass store{f': {quote}' if quote else ''}",
                category="unavailable",
                hint=(gpg_hint(stderr) or PASS_GPG_HINT) + _PREFLIGHT_HINT_SUFFIX,
            )
        data = completed.stdout


def _probe(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run a short usability probe; ``None`` when it cannot run or hangs."""
    try:
        return subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
            cwd=command_folder(),
        )
    except OSError, subprocess.TimeoutExpired:
        return None


def _gpg_recipients() -> list[str]:
    """The key ids in the store's ``.gpg-id``, read as ``pass`` does (``#`` starts a comment)."""
    try:
        text = (_password_store() / ".gpg-id").read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return []
    return [ident for line in text.splitlines() if (ident := line.split("#", 1)[0].strip())]


def pick_store(name: StoreName | None = None) -> TokenStore | None:
    """The named store when usable (else an error), or the first usable one."""
    if name is not None:
        store = next(store for store in STORES if store.name == name)
        # An explicit `--store pass` skips the key probe; pass then speaks for itself.
        problem = pass_problem(probe_key=False) if name == "pass" else None
        if problem is not None or (name != "pass" and not store.usable()):
            message = problem or f"{name} is not usable on this machine"
            if problem and not problem.startswith(name):
                message = f"{name}: {problem}"
            # a store this machine lacks or can't run: retrying won't bring it (exit 4)
            raise ConfigError(message)
        return store
    return next((store for store in STORES if store.usable()), None)


def usable_stores() -> list[TokenStore]:
    """Every store that works on this machine, in the order they are tried."""
    return [store for store in STORES if store.usable()]


NO_STORE = "no password store works on this machine"


def no_store() -> tuple[str, str]:
    """Why no password store works here, and the step that makes one work.

    ``("no password store works on this machine: pass is installed but not
    initialised", "run `pass init <gpg-id>`")``; the step is empty when
    untaped knows none (no store's program is installed).
    """
    trouble = pass_trouble() if find_program("pass") else None
    if trouble is None:
        uses = "macOS security, secret-tool with a Secret Service, or pass with a gpg key"
        return f"{NO_STORE} (untaped uses {uses})", ""
    fact, fix = trouble
    if not fact.startswith("pass "):
        fact = f"pass is installed, but {fact}"
    return f"{NO_STORE}: {fact}", fix


def _quoted(text: str) -> str:
    """``text`` as one argument of a ``security -i`` command line."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _password_store() -> Path:
    return Path(os.environ.get("PASSWORD_STORE_DIR") or Path.home() / ".password-store")


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _run(
    argv: list[str],
    *,
    stdin: str | None = None,
    check: bool = True,
    capture_stderr: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a store command; ``check`` raises on a non-zero exit."""
    program = argv[0]
    # `security` is read for the locked-keychain message, and `-i` input
    # (the hex token) must never be echoed back.
    secure = program == "security"
    is_pass = program == "pass"
    completed = run_command(
        argv, label=repr(program), stdin=stdin, capture_stderr=capture_stderr or secure or is_pass
    )
    if secure and (_LOCKED in completed.stderr or _LOCKED in completed.stdout):
        raise ConfigError(
            "the macOS keychain is locked; run `security unlock-keychain` and try again",
            category="unavailable",
        )
    if check and completed.returncode != 0:
        raise command_failure(repr(program), completed, is_pass=is_pass)
    return completed


__all__ = [
    "NO_STORE",
    "PASS_GPG_HINT",
    "StoreName",
    "TokenStore",
    "no_store",
    "pass_problem",
    "pick_store",
    "usable_stores",
]
