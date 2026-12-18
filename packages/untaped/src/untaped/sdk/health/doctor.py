"""Doctor checks: the :class:`DoctorCheck` block, the row it returns, and the checks plugins reuse.

A plugin class holds a :class:`DoctorCheck`, :class:`OnlineCheck` or
:class:`ExecutableCheck`; each body gets a :class:`PluginContext` and
returns a :class:`DoctorResult`, one row of ``untaped doctor``. An
:class:`ExecutableCheck` reads the local machine only, and an
:class:`OnlineCheck` is the one online check: ``doctor --online`` runs it to
contact the configured service.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Literal, get_args

from pydantic import BaseModel

from untaped.runtime.settings import plugins_root
from untaped.sdk._block import OwnedBlock
from untaped.sdk._parameter_marks import deprecated_parameters
from untaped.sdk._run import PluginHandle
from untaped.sdk.errors import HttpError, UntapedError
from untaped.sdk.health._setup_status import (
    fix_command,
    rejected_advice,
    shown_value,
    unset_fields,
)
from untaped.sdk.health.marks import MarkedField, SetupMarks, section_marks
from untaped.sdk.marks import UntapedDeprecationWarning, deprecated
from untaped.sdk.network.auth import find_program
from untaped.sdk.network.credentials import UnreadableCredential

if TYPE_CHECKING:
    from untaped.runtime.run_output import Diagnostics
    from untaped.sdk.plugin import SpelledCommand


#: Whether a check contacts a service: ``offline`` never, ``online`` only under
#: ``doctor --online``, ``both`` from local state offline and the service under ``--online``.
type Network = Literal["offline", "online", "both"]


class DoctorCheck(OwnedBlock):
    """A health check contributed by core or a plugin.

    A plugin class holding it names it: ``store = DoctorCheck(title=..., run=...)``
    is the check ``<plugin>.store``. ``network`` says whether it contacts a
    remote service: an ``offline`` check never does; an ``online`` one runs
    only under ``untaped doctor --online``; a ``both`` one runs every time,
    reading local state offline and contacting the service under
    ``--online`` (its body reads which from ``ctx.online``). Setup's plan
    and the check of candidate settings run the ``online`` and ``both`` ones.
    """

    block_kind = "doctor-check"
    name_style = "kebab"

    title: str
    run: Callable[[PluginContext], DoctorResult]
    network: Network

    @deprecated_parameters
    def __init__(
        self,
        *,
        title: str,
        run: Callable[[PluginContext], DoctorResult],
        network: Network = "offline",
        online: Annotated[
            bool | None, deprecated(removed_in=14, replacement='network="online"')
        ] = None,
    ) -> None:
        super().__init__()
        if network not in get_args(Network.__value__):
            raise ValueError(f"DoctorCheck(network=) is offline, online or both, not {network!r}")
        if online is not None:
            if network != "offline":
                raise TypeError("DoctorCheck takes network= or the deprecated online=, not both")
            network = "online" if online else "offline"
        self.title = title
        self.run = run
        self.network = network

    @property
    @deprecated(removed_in=14, replacement="DoctorCheck.network")
    @warnings.deprecated(
        "DoctorCheck.online is deprecated and will be removed in 14.0; use DoctorCheck.network",
        category=UntapedDeprecationWarning,
    )
    def online(self) -> bool:
        """Whether only ``doctor --online`` runs it: ``network == "online"``."""
        return self.network == "online"

    @property
    def id(self) -> str:
        """``<plugin>.<name>``."""
        return f"{self.plugin}.{self.name}"

    def __repr__(self) -> str:
        return f"DoctorCheck({self.where!r}, title={self.title!r})"


@dataclass(frozen=True)
class DoctorResult:
    """Outcome of one doctor-check body.

    ``ok=False`` is a failed row (doctor exits 1). ``ok=True`` with
    ``warn=True`` is a ``warn`` row: worth attention (a deprecated setting,
    say) but not a failure, so doctor still exits 0. ``fix`` is the
    ``untaped`` command (without the program name) that repairs a failed or
    warned row: a command named by its class (``Refresh.spelled()``), a
    string (split like a shell would) or an argv list; a value the user
    supplies is a ``<NAME>`` placeholder. Doctor emits it as
    the row's ``fix`` argv and shows it under the row, ``--profile`` first:
    the one profile a command writes to, or for a login of a declared
    credential (``auth login <plugin>``) the run's whole pick, from which it
    reads its server (:meth:`Credential.login_argv`).

    ``automatic=True`` says the fix is safe to run unattended: it needs no
    ``<NAME>`` value, no terminal input and no confirmation, it takes
    ``--format``, and it carries any ``--yes`` it needs itself. It also asks
    for and prints no secret. Doctor fails the row
    when an automatic fix is missing or has a placeholder.

    The row's id is its check's: core names the row after the ``DoctorCheck``
    the body belongs to, so a body leaves ``id`` out. The SDK's built-in
    checks (``ProgramCheck``, ``OnlineCheck``, the setup row) pass their
    check's ``id``, and a different one fails the row.
    """

    ok: bool
    detail: str
    id: str | None = field(default=None, kw_only=True)
    warn: bool = False
    fix: SpelledCommand | str | list[str] | None = None
    automatic: bool = False


@dataclass(frozen=True)
class PluginContext:
    """Frozen per-invocation snapshot handed to a doctor check's body.

    ``owner`` names the plugin the body runs for, which core sets; the body
    reaches its folder as ``ctx.plugin.dir``, as a command does.
    """

    settings: BaseModel | None
    owner: str | None = None
    #: Whether this run may contact services (``doctor --online``, setup's plan): what a
    #: ``network="both"`` check reads to choose between local state and its service.
    online: bool = False

    @property
    def plugin(self) -> PluginHandle:
        """The plugin the body runs for: its folder and the files it names."""
        if self.owner is None:
            raise LookupError("this context runs for no plugin: core sets owner= when it builds it")
        return PluginHandle(name=self.owner, home=plugins_root().parent)

    @property
    def diag(self) -> Diagnostics:
        """The stderr handle, as on a command's context: resolved at each call."""
        from untaped.runtime.run_output import Diagnostics  # noqa: PLC0415 - imports the SDK

        return Diagnostics()


def _on_path(check_id: str, program: str, *, purpose: str) -> DoctorResult:
    found = find_program(program)
    if found is None:
        return DoctorResult(
            id=check_id,
            ok=True,
            warn=True,
            detail=f"`{program}` not found on PATH; {purpose} will fail",
        )
    return DoctorResult(id=check_id, ok=True, detail=found)


class ExecutableCheck(DoctorCheck):
    """A program on ``PATH``: ``git = ExecutableCheck("git", purpose="cloning")``.

    Held by a plugin class, it is the check ``<plugin>.<attribute>``; a
    missing program is a warning naming ``purpose``, what fails without it.
    """

    program: str
    purpose: str

    def __init__(self, program: str, *, purpose: str) -> None:
        super().__init__(title=f"{program} on PATH", run=self._run)
        self.program = program
        self.purpose = purpose

    def _run(self, _ctx: PluginContext) -> DoctorResult:
        return _on_path(self.id, self.program, purpose=self.purpose)


def _probed(
    check_id: str, settings: BaseModel | None, *, section: str, probe: Callable[[], str]
) -> DoctorResult:
    """:class:`OnlineCheck`'s row: ``probe`` run against the settings, when they are set up."""
    if settings is None:
        return DoctorResult(id=check_id, ok=True, detail="skipped: settings did not load")
    marks = section_marks(section, type(settings)) or SetupMarks(())
    return _marked_probe(check_id, settings, marks, section=section, probe=probe)


class OnlineCheck(DoctorCheck):
    """The plugin's service reached through ``probe``, under ``doctor --online`` only.

    ``probe = OnlineCheck(probe=whoami)`` on a plugin class is the check
    ``<plugin>.probe`` over the plugin's own settings section, run
    against the profile this run picks inside :func:`untaped.sdk.network.upstream.quick_probe`
    (no retries, a short timeout), once every field the plugin marks as needed is
    set; ``title`` defaults to ``<plugin> API reachable``.
    """

    probe: Callable[[], str]

    def __init__(self, *, probe: Callable[[], str], title: str | None = None) -> None:
        super().__init__(title=title or "", run=self._run, network="online")
        self.probe = probe

    @property
    def title(self) -> str:
        return self._title or f"{self.plugin} API reachable"

    @title.setter
    def title(self, value: str) -> None:
        self._title = value or None

    def __repr__(self) -> str:
        return f"OnlineCheck({self.where!r}, title={self._title!r})"

    def _run(self, ctx: PluginContext) -> DoctorResult:
        return _probed(self.id, ctx.settings, section=self.plugin, probe=self.probe)


def _marked_probe(
    check_id: str,
    settings: BaseModel,
    marks: SetupMarks,
    *,
    section: str,
    probe: Callable[[], str],
) -> DoctorResult:
    """``probe`` for a plugin that marks what it needs: only once every marked field is set.

    A rejected secret names its login under the run's pick, or the variable it came from
    when no login replaces it; a stored secret that could not be read names that login
    too, or the way out its failure gives; an untrusted certificate the setting that trusts
    its CA (the server's own when it has one, else ``untaped.http.ca_bundle_path``); any
    other failure names the marked fields' values and
    the command that sets the first of them (none when every mark is a secret).
    """
    if unset_fields(settings, marks):
        # Core's `setup` row says what is missing.
        return DoctorResult(id=check_id, ok=True, detail="skipped: not set up")
    from untaped.sdk.network.http import _trust_command  # noqa: PLC0415 - only to probe
    from untaped.sdk.network.upstream import quick_probe  # noqa: PLC0415 - only to probe

    try:
        with quick_probe():
            detail = probe()
    except Exception as exc:
        line = _first_line(exc)
        if isinstance(exc, UntapedError):
            detail = line or type(exc).__name__
        else:
            # Not a service error (e.g. an unexpected response shape): keep one
            # line, never the response body a validation dump would carry.
            detail = f"{type(exc).__name__}: {line}".rstrip(": ")
        chain = list(_causes(exc))
        unreadable = next((each for each in chain if isinstance(each, UnreadableCredential)), None)
        if unreadable is not None:
            # The stored secret's failure, not the server's: its login, or its own way out.
            if unreadable.login is None and unreadable.hint:
                detail = f"{detail}; {unreadable.hint}"
            return DoctorResult(id=check_id, ok=False, detail=detail, fix=unreadable.login)
        secret = marks.default_secret or next(iter(marks.secrets), None)
        if secret is not None and _rejected(chain):
            advice, login = rejected_advice(settings, secret)
            fix = fix_command(secret, marks, section=section) if login else None
            detail = f"{detail}; {advice}" if advice else detail
            return DoctorResult(id=check_id, ok=False, detail=detail, fix=fix)
        trust = _trust_command(exc)
        if trust is not None:
            return DoctorResult(id=check_id, ok=False, detail=detail, fix=trust)
        plain = [field for field in marks.required if not field.is_secret]
        if plain:
            shown = ", ".join(f"{section}.{field.key} {_shown(settings, field)}" for field in plain)
            detail = f"{detail} ({shown})"
        fix = fix_command(plain[0], marks, section=section) if plain else None
        return DoctorResult(id=check_id, ok=False, detail=detail, fix=fix)
    return DoctorResult(id=check_id, ok=True, detail=detail)


def _shown(settings: BaseModel, field: MarkedField) -> str:
    """``is <value>``, or ``is set`` for a masked one: a failure line never prints a secret."""
    return "is set" if field.masked else f"is {shown_value(settings, field)}"


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else ""


def _rejected(chain: list[BaseException]) -> bool:
    return any(isinstance(error, HttpError) and error.status_code in (401, 403) for error in chain)


def _causes(exc: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__
