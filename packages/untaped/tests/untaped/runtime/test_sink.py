"""The one stderr writer: no interleaving, no deadlocks, a run's output, muting and holds."""

from __future__ import annotations

import contextvars
import io
import json
import logging
import threading
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, redirect_stderr
from typing import Any

import pytest
from pydantic import BaseModel
from rich.text import Text

from core_test_support.runtime.run import quiet
from untaped.core.commands import fix
from untaped.runtime import verbose
from untaped.runtime.run import entered, start_run
from untaped.runtime.run_output import (
    Diagnostics,
    current_sink,
    exit_on_counted_failure,
    failure_exit_code,
)
from untaped.screen.core import Cmd, Quit, Screen
from untaped.sdk import Plugin
from untaped.sdk._run import Run, recording, run_or_none
from untaped.sdk._theme import ThemeSpec
from untaped.sdk._ui import Ui
from untaped.sdk.diagnostic import Debug, Diagnostic, Failure, Message
from untaped.sdk.errors import ConfigError, UntapedError
from untaped.sdk.testing import ScriptedTerminal, TtyStringIO, install

_DEADLINE = 10.0


def _opened() -> AbstractContextManager[Run]:
    """A run of its own for the block, entered as an invocation's: its output open."""
    return entered(start_run())


def _worker(target: Callable[[], None]) -> threading.Thread:
    """A thread that starts in a copy of its starter's context, as untaped's own threads do."""
    context = contextvars.copy_context()
    return threading.Thread(target=lambda: context.run(target), daemon=True)


def _bare_thread(target: Callable[[], None]) -> threading.Thread:
    """A thread that starts from an empty context, as a library's own thread would."""
    empty = contextvars.Context()
    return threading.Thread(target=lambda: empty.run(target), daemon=True)


def _finishes(target: Callable[[], None]) -> None:
    """Run ``target`` on a thread and fail (instead of hanging) if it never returns."""
    errors: list[BaseException] = []

    def run() -> None:
        try:
            target()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(_DEADLINE)
    assert not worker.is_alive(), "deadlocked"
    if errors:
        raise errors[0]


# ---- (1) no interleaving ----------------------------------------------------


def test_json_lines_from_the_main_and_a_worker_never_interleave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UNTAPED_DIAGNOSTICS", "json")
    stream = io.StringIO()

    def failures() -> None:
        for n in range(1_000):
            current_sink().emit(Failure.from_exception(ConfigError(f"bad {n}", category="auth")))

    codes: list[int] = []

    def run() -> None:
        with redirect_stderr(stream), _opened():
            other = _worker(failures)
            other.start()
            for n in range(10_000):
                Diagnostics().warning(f"warning {n}")
            other.join(_DEADLINE)
            codes.append(failure_exit_code())

    _finishes(run)
    [code] = codes
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert len(lines) == 11_000
    assert sum(line["kind"] == "untaped.failure" for line in lines) == 1_000
    assert code == 4


def test_text_lines_stay_whole_around_the_spinner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")  # the lines' layout, not their labels' colour
    stream = TtyStringIO()

    def failures() -> None:
        for n in range(500):
            Diagnostics().failure(ConfigError(f"bad {n}"))

    codes: list[int] = []

    def run() -> None:
        with redirect_stderr(stream), _opened():
            with Diagnostics().progress("Working"):
                other = _worker(failures)
                other.start()
                for n in range(2_000):
                    Diagnostics().warning(f"careful {n}")
                other.join(_DEADLINE)
            codes.append(failure_exit_code())

    _finishes(run)
    [code] = codes

    *lines, _last = stream.getvalue().split("\n")
    shown = [line.rsplit("\r", 1)[-1] for line in lines]
    assert sorted(shown) == sorted(
        [f"warning: careful {n}" for n in range(2_000)] + [f"error: bad {n}" for n in range(500)]
    )
    # The spinner is redrawn after each line, so it is cleared before the next one.
    assert sum("Working" in line for line in lines[1:]) > len(lines) // 2
    assert code == 4


# ---- (2) and (3) no deadlocks -----------------------------------------------


def test_a_renderer_that_emits_while_lines_are_held_does_not_deadlock() -> None:
    stream = io.StringIO()

    def rendered(colour: bool) -> str:
        del colour
        current_sink().emit(Message(level="warning", message="from the renderer"))
        return "outer"

    def run() -> None:
        with redirect_stderr(stream), _opened():
            with current_sink().hold():
                current_sink().emit(Message(level="info", message="o"), rendered=rendered)
            current_sink().close()

    _finishes(run)
    assert stream.getvalue() == "warning: from the renderer\nouter\n"


def test_a_renderer_that_logs_and_two_writing_threads_do_not_deadlock() -> None:
    stream = TtyStringIO()

    def rendered(colour: bool) -> str:
        del colour
        logging.getLogger("untaped.test").debug("rendering")
        return "line"

    def writer() -> None:
        for _ in range(200):
            current_sink().emit(Message(level="info", message="x"), rendered=rendered)

    def run() -> None:
        with redirect_stderr(stream), _opened() as opened:
            verbose.enable(opened)
            with Diagnostics().progress("Busy"):
                other = threading.Thread(target=contextvars.copy_context().run, args=(writer,))
                other.start()
                writer()
                other.join(_DEADLINE)

    _finishes(run)
    shown = [line.rsplit("\r", 1)[-1] for line in stream.getvalue().split("\n")[:-1]]
    assert shown.count("line") == 400
    assert shown.count("DEBUG untaped.test: rendering") == 400


# ---- (4) to (6) each run's output -------------------------------------------


def test_nested_and_sequential_runs_each_count_on_their_own_output() -> None:
    with redirect_stderr(io.StringIO()), _opened() as outer:
        with _opened() as inner:
            assert inner.diag is not outer.diag
            Diagnostics().failure(ConfigError("inner", category="auth"))
            assert failure_exit_code() == 4
        assert run_or_none() is outer
        exit_on_counted_failure()  # the inner run's failure is its own
    with _opened():
        pass

    assert run_or_none() is None


def test_runs_overlapping_on_two_threads_keep_their_own_sinks() -> None:
    first_in, second_in, first_out = threading.Event(), threading.Event(), threading.Event()
    seen: dict[str, object] = {}

    def first() -> None:
        with _opened():
            seen["first"] = current_sink()
            first_in.set()
            second_in.wait(_DEADLINE)
        first_out.set()

    def second() -> None:
        first_in.wait(_DEADLINE)
        with _opened():
            mine = current_sink()
            second_in.set()
            first_out.wait(_DEADLINE)
            seen["second"] = mine
            seen["second after first left"] = current_sink()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for each in threads:
        each.start()
    for each in threads:
        each.join(_DEADLINE)

    assert seen["second"] is seen["second after first left"]
    assert seen["second"] is not seen["first"]
    assert run_or_none() is None


def test_a_bare_thread_writes_to_the_default_sink_and_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thread that copies no context is off every run: its line goes to the default sink."""
    monkeypatch.delenv("UNTAPED_DIAGNOSTICS", raising=False)
    stream = io.StringIO()

    def late() -> None:
        current_sink().emit(Failure.from_exception(ConfigError("late", category="auth")))

    with redirect_stderr(stream), _opened():
        straggler = _bare_thread(late)
        straggler.start()
        straggler.join(_DEADLINE)
        assert failure_exit_code() == 1  # nothing counted: a failed run's floor, not auth's 4
    assert stream.getvalue() == "error: late\n"


# ---- (7) and (8) close and the default sink ---------------------------------


def test_close_twice_is_a_no_op_and_a_later_line_writes_plainly() -> None:
    stream = io.StringIO()
    with redirect_stderr(stream), _opened():
        sink = current_sink()
        with sink.hold():
            sink.emit(Message(level="warning", message="held"))
            sink.close()
            sink.close()
            assert stream.getvalue() == "warning: held\n"
            straggler = _bare_thread(lambda: sink.emit(Message(level="warning", message="late")))
            straggler.start()
            straggler.join(_DEADLINE)

    assert stream.getvalue() == "warning: held\nwarning: late\n"


def test_the_default_sink_writes_to_the_stderr_of_the_moment(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A line off every run goes to the default text sink."""
    assert run_or_none() is None
    current_sink().emit(Message(level="warning", message="unscoped"))

    assert capsys.readouterr().err == "warning: unscoped\n"


# ---- (9) and (10) what a line is, and what counts ---------------------------


def test_a_kindless_diagnostic_is_refused() -> None:
    class _Loose(Diagnostic):
        level = "warning"

    with pytest.raises(TypeError, match="declares no kind"):
        current_sink().emit(_Loose(message="x"))


class _QuotaFailure(Failure):
    quota: int


class _NoSettings(BaseModel):
    """Acme configures nothing."""


class Acme(Plugin):
    """Lists ``_QuotaFailure``, so it is a line of its own."""

    settings = _NoSettings
    records = (_QuotaFailure,)


def test_a_failure_subclass_counts_and_emit_counts_like_failure() -> None:
    with redirect_stderr(io.StringIO()):
        with install(Acme).running():
            current_sink().emit(
                _QuotaFailure(message="over", category="unavailable", system="acme", quota=3)
            )
            assert failure_exit_code() == 5
        with _opened():
            Diagnostics().failure(ConfigError("bad", category="auth"))
            emitted = failure_exit_code()
        with _opened():
            current_sink().emit(Failure.from_exception(ConfigError("bad", category="auth")))
            assert failure_exit_code() == emitted == 4


def test_a_kindless_failure_subclass_is_printed_as_a_plain_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Payload(Failure):
        extra: int = 0

    monkeypatch.setenv("UNTAPED_DIAGNOSTICS", "json")
    stream = io.StringIO()
    with redirect_stderr(stream), _opened():
        Diagnostics().failure(_Payload(message="m", category="failed", system="x", extra=1))

    assert json.loads(stream.getvalue())["kind"] == "untaped.failure"
    assert "extra" not in json.loads(stream.getvalue())


# ---- (11) and (12) quiet and verbose ----------------------------------------


def test_quiet_mutes_info_success_and_progress_only() -> None:
    stream = io.StringIO()
    with redirect_stderr(stream), entered(quiet(start_run())):
        diag = Diagnostics()
        diag.info("info")
        diag.success("success")
        with diag.progress("progress"):
            pass
        diag.warning("warning")
        diag.hint("hint")
        diag.failure(ConfigError("failure"))

    assert stream.getvalue() == "warning: warning\nhint: hint\nerror: failure\n"


@pytest.mark.parametrize("structured", [False, True])
def test_quiet_never_mutes_an_unmuted_info(
    structured: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if structured:
        monkeypatch.setenv("UNTAPED_DIAGNOSTICS", "json")
    stream = io.StringIO()
    with redirect_stderr(stream), entered(quiet(start_run())):
        diag = Diagnostics()
        diag.info("a preview", unmuted=True)
        diag.info(Text("a styled preview", style="bold"), unmuted=True)
        diag.info("commentary")
        diag.success("done")

    if structured:
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        assert [line["message"] for line in lines] == ["a preview", "a styled preview"]
    else:
        assert stream.getvalue() == "a preview\na styled preview\n"


@pytest.mark.parametrize("muted", [False, True])
def test_a_blank_info_is_a_text_separator(muted: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    text, structured = io.StringIO(), io.StringIO()
    with redirect_stderr(text), _opened() as run:
        if muted:
            quiet(run)
        Diagnostics().info("")
    monkeypatch.setenv("UNTAPED_DIAGNOSTICS", "json")
    with redirect_stderr(structured), _opened() as run:
        if muted:
            quiet(run)
        Diagnostics().info("")

    assert text.getvalue() == ("" if muted else "\n")
    assert structured.getvalue() == ""


def test_a_message_masks_url_passwords_on_the_wire_only(monkeypatch: pytest.MonkeyPatch) -> None:
    text, structured = io.StringIO(), io.StringIO()
    line = "  from https://u:secret@host/pack.git"
    with redirect_stderr(text), _opened():
        Diagnostics().info(line)
    monkeypatch.setenv("UNTAPED_DIAGNOSTICS", "json")
    with redirect_stderr(structured), _opened():
        Diagnostics().info(line)
        Diagnostics().warning(line)

    assert text.getvalue() == line + "\n"
    messages = [json.loads(each)["message"] for each in structured.getvalue().splitlines()]
    # Unlike ``echo``, the text is kept as the line shows it: leading spaces too.
    assert messages == ["  from https://u:***@host/pack.git"] * 2


@pytest.mark.parametrize("structured", [False, True])
def test_debug_lines_appear_only_under_verbose(
    monkeypatch: pytest.MonkeyPatch, structured: bool
) -> None:
    if structured:
        monkeypatch.setenv("UNTAPED_DIAGNOSTICS", "json")
    silent, loud = io.StringIO(), io.StringIO()
    debug = Debug(logger="untaped.http", message="GET /")
    with redirect_stderr(silent), _opened():
        current_sink().emit(debug)
    with redirect_stderr(loud), _opened() as run:
        verbose.enable(run)
        current_sink().emit(debug)

    assert silent.getvalue() == ""
    if structured:
        assert json.loads(loud.getvalue()) == {
            "level": "debug",
            "kind": "untaped.debug",
            "logger": "untaped.http",
            "message": "GET /",
        }
    else:
        assert loud.getvalue() == "DEBUG untaped.http: GET /\n"


# ---- (13) and (14) screens and the relay ------------------------------------


class _EmittingBackend(ScriptedTerminal):
    """Emits a warning while its screen runs, then quits with ``done``."""

    def run_screen[M, R](self, screen: Screen[M, R], *, theme: ThemeSpec) -> Any:
        del theme
        Diagnostics().warning("while the screen ran")
        self.mid_screen = self.stream.getvalue()
        return Quit("done")

    stream: io.StringIO
    mid_screen: str = ""


def _screen() -> Screen[str, str]:
    def update(model: str, message: object) -> tuple[str, Sequence[Cmd]]:
        del message
        return model, []

    return Screen(
        init=lambda: ("", []),
        update=update,
        view=lambda model, frame: "x",
        title="t",
        command="untaped demo",
        alternative="untaped demo --x",
    )


@pytest.mark.parametrize("structured", [False, True])
def test_lines_emitted_while_a_screen_runs_print_after_it(
    monkeypatch: pytest.MonkeyPatch, structured: bool
) -> None:
    if structured:
        monkeypatch.setenv("UNTAPED_DIAGNOSTICS", "json")
    monkeypatch.setenv("NO_COLOR", "1")  # when the lines print, not their labels' colour
    stream = TtyStringIO()
    backend = _EmittingBackend()
    backend.stream = stream
    ui = Ui(stdin=TtyStringIO(), stderr=TtyStringIO(), prompt_backend=backend)
    with redirect_stderr(stream), _opened():
        assert ui.run(_screen()) == "done"

    if structured:
        assert backend.mid_screen != ""  # the JSON sink is never held
    else:
        assert backend.mid_screen == ""
        assert stream.getvalue() == "warning: while the screen ran\n"


def test_the_fix_relay_writes_through_the_sink_around_the_spinner() -> None:
    stream = TtyStringIO()
    child = io.StringIO("child line one\nchild line two\n")
    into: list[str] = []
    with redirect_stderr(stream), _opened(), Diagnostics().progress("Fixing"):
        fix._drain(child, into, relay=True)

    lines = stream.getvalue().split("\n")
    assert [line.rsplit("\r", 1)[-1] for line in lines[:2]] == ["child line one", "child line two"]
    assert "Fixing" in lines[1]  # redrawn after the first relayed line
    assert into == ["child line one\n", "child line two\n"]


def test_a_failure_line_counts_and_a_warning_does_not() -> None:
    with redirect_stderr(io.StringIO()), _opened():
        Diagnostics().warning("y")
        exit_on_counted_failure()  # a warning counts nothing
        Diagnostics().failure(UntapedError("x"))
        with pytest.raises(SystemExit) as exited:
            exit_on_counted_failure()

    assert exited.value.code == 1


def test_a_run_records_into_the_recorder_it_was_built_with() -> None:
    with redirect_stderr(io.StringIO()), _opened():
        with recording() as later:
            Diagnostics().warning("before")  # the run was built outside the block
            with _opened():
                Diagnostics().warning("inside")
        with _opened():
            Diagnostics().warning("after")

    assert [each.message for each in later] == ["inside"]


def test_two_threads_recording_at_once_keep_their_own_records() -> None:
    a_in, b_in, a_out = threading.Event(), threading.Event(), threading.Event()
    got: dict[str, list[str]] = {}

    def first() -> None:
        with recording() as mine:
            a_in.set()
            assert b_in.wait(_DEADLINE)  # the other thread's block is open
            with _opened():
                Diagnostics().warning("from first")
        got["first"] = [each.message for each in mine]
        a_out.set()

    def second() -> None:
        assert a_in.wait(_DEADLINE)
        with recording() as mine:
            b_in.set()
            assert a_out.wait(_DEADLINE)  # the first block closed meanwhile
        got["second"] = [each.message for each in mine]

    with redirect_stderr(io.StringIO()):
        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(_DEADLINE)
        with recording() as after, _opened():
            Diagnostics().warning("after both")
    assert got == {"first": ["from first"], "second": []}
    assert [each.message for each in after] == ["after both"]


def test_recorded_diagnostics_are_the_lines_shown() -> None:
    with recording() as emitted, redirect_stderr(io.StringIO()), entered(quiet(start_run())):
        Diagnostics().info("muted")
        Diagnostics().warning("kept")
        current_sink().emit(Debug(logger="untaped.x", message="hidden"))

    assert [each.message for each in emitted] == ["kept"]
