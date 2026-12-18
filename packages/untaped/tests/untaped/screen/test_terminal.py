"""The terminal adapter against real prompt_toolkit, with pipe input and recorded output."""

from __future__ import annotations

import asyncio
import contextvars
import io
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from prompt_toolkit.application.current import set_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.input import PipeInput, create_pipe_input
from prompt_toolkit.key_binding.key_processor import KeyPress as PtkKeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import ColorDepth, DummyOutput, Output
from prompt_toolkit.output.vt100 import Vt100_Output

from untaped.runtime.theme import BUILTIN_THEMES
from untaped.screen import terminal
from untaped.screen.core import Cancel, Cmd, Frame, KeyPress, Paste, Quit, Resize, Screen
from untaped.screen.terminal import TerminalHost, build_application, run_terminal_screen
from untaped.sdk import _process_groups
from untaped.sdk.process import ProcessResult, run_process

THEME = BUILTIN_THEMES["default"]
ENTER = "\r"
ESC = "\x1b"
F1 = "\x1bOP"  # an escape sequence no screen binds
ALT_SCREEN_ON = "\x1b[?1049h"
ALT_SCREEN_OFF = "\x1b[?1049l"


@dataclass(frozen=True)
class Model:
    text: str = ""
    late: bool = False


@dataclass(frozen=True)
class Late:
    """The message a command sends after the screen is gone."""


class Typing:
    """A screen that types printable keys into its model and quits with it on enter."""

    def __init__(
        self, *, layout: str = "full", extra: Callable[[Model, object], object] | None = None
    ) -> None:
        self.seen: list[object] = []
        self.threads: list[str] = []
        self._extra = extra
        self.screen: Screen[Model, str] = Screen(
            init=lambda: (Model(), []),
            update=self._update,
            view=lambda model, frame: f"typed: {model.text}",
            title="Typing",
            command="untaped typing",
            alternative="untaped typing --format json",
            layout=layout,  # type: ignore[arg-type]
        )

    def _update(self, model: Model, message: object) -> tuple[Model, Sequence[Cmd]]:
        self.seen.append(message)
        self.threads.append(threading.current_thread().name)
        if self._extra is not None:
            handled = self._extra(model, message)
            if handled is not None:
                return handled  # type: ignore[return-value]
        match message:
            case KeyPress("enter"):
                return model, [Cmd.send(Quit(model.text))]
            case KeyPress(name) if len(name) == 1:
                return replace(model, text=model.text + name), []
            case Paste(text):
                return replace(model, text=model.text + text), []
        return model, []


def _run(
    typing: Typing, keys: str, *, output: Output | None = None, close: bool = True
) -> Quit[str] | Cancel:
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        if close:
            pipe.close()  # a missing quit reads EOF instead of hanging
        return run_terminal_screen(
            typing.screen, input=pipe, output=output or DummyOutput(), theme=THEME
        )


def _key_names(typing: Typing) -> list[str]:
    return [message.name for message in typing.seen if isinstance(message, KeyPress)]


class Recorder:
    """An output that records its escapes and has a size tests can change."""

    def __init__(self, size: tuple[int, int] = (80, 24), term: str = "xterm-256color") -> None:
        self.buffer = io.StringIO()
        self.size = Size(rows=size[1], columns=size[0])
        self.output = Vt100_Output(
            self.buffer, get_size=lambda: self.size, term=term, enable_cpr=False
        )

    def text(self) -> str:
        return self.buffer.getvalue()


@contextmanager
def _threaded(
    typing: Typing, output: Output | None = None
) -> Iterator[tuple[PipeInput, threading.Thread, list[object]]]:
    """Run ``typing`` on a worker thread so a test can steer it and look at its output."""
    outcome: list[object] = []
    with create_pipe_input() as pipe:

        def work() -> None:
            try:
                outcome.append(
                    run_terminal_screen(
                        typing.screen, input=pipe, output=output or DummyOutput(), theme=THEME
                    )
                )
            except BaseException as error:  # reported through the outcome list
                outcome.append(error)

        thread = threading.Thread(target=work, name="test-screen", daemon=True)
        thread.start()
        try:
            yield pipe, thread, outcome
        finally:
            pipe.close()
            thread.join(timeout=5)
        assert not thread.is_alive(), "the screen did not end"


def _wait_for(condition: Callable[[], bool], *, what: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.005)


def test_a_tiny_screen_runs_end_to_end() -> None:
    typing = Typing()
    outcome = _run(typing, "hi there" + ENTER)
    assert outcome == Quit("hi there")
    assert typing.seen[0] == KeyPress("h")


def test_paste_arrives_as_one_message() -> None:
    typing = Typing()
    outcome = _run(typing, "\x1b[200~pasted text\x1b[201~" + ENTER)
    assert outcome == Quit("pasted text")
    assert [m for m in typing.seen if isinstance(m, Paste)] == [Paste("pasted text")]
    assert not [m for m in typing.seen if isinstance(m, KeyPress) and m.name != "enter"]


def test_a_paste_keeps_its_line_breaks_and_tabs_and_drops_other_control_characters() -> None:
    # What a line break means is the component's to say: a one-line input joins the
    # lines, a list editor makes an item of each.
    typing = Typing()
    _run(typing, "\x1b[200~a\tb\r\nc\rd\ne\x00\x07f\x1b[201~" + ENTER)
    assert [m for m in typing.seen if isinstance(m, Paste)] == [Paste("a\tb\nc\nd\nef")]


def test_format_characters_are_typed_and_pasted_as_text() -> None:
    joined = "a\u200cb\u200dc\u00a0d"
    typing = Typing()
    assert _run(typing, joined + "\x1b[200~" + joined + "\x1b[201~" + ENTER) == Quit(joined * 2)
    assert Paste(joined) in typing.seen


def test_unbound_escape_sequences_do_not_type() -> None:
    typing = Typing()
    outcome = _run(typing, F1 + "api" + ENTER)
    assert outcome == Quit("api")


def test_named_keys_arrive_by_name() -> None:
    typing = Typing()
    keys = "\x1b[A\x1b[B\x1b[D\x1b[C\x1b[H\x1b[F\t\x1b[Z\x7f\x1b[3~\x15\x17\x04\x12" + ENTER
    _run(typing, keys)
    names = [m.name for m in typing.seen if isinstance(m, KeyPress)]
    assert names == [
        "up",
        "down",
        "left",
        "right",
        "home",
        "end",
        "tab",
        "shift-tab",
        "backspace",
        "delete",
        "ctrl-u",
        "ctrl-w",
        "ctrl-d",
        "ctrl-r",
        "enter",
    ]


def test_the_line_editing_keys_arrive_by_name() -> None:
    typing = Typing()
    _run(typing, "\x01\x05\x0b\x1b[1;5D\x1b[1;5C\x1b[3;5~" + ENTER)
    assert _key_names(typing) == [
        "ctrl-a",
        "ctrl-e",
        "ctrl-k",
        "ctrl-left",
        "ctrl-right",
        "ctrl-delete",
        "enter",
    ]


def test_the_page_keys_arrive_by_name() -> None:
    typing = Typing()
    _run(typing, "\x1b[5~\x1b[6~" + ENTER)
    assert _key_names(typing) == ["pageup", "pagedown", "enter"]


def test_the_ctrl_c_key_is_a_message_the_screen_can_handle() -> None:
    def handle(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if message == KeyPress("ctrl-c"):
            return replace(model, text=model.text + "!"), []
        return None

    typing = Typing(extra=handle)
    assert _run(typing, "a\x03\x13" + ENTER) == Quit("a!")
    assert [m.name for m in typing.seen if isinstance(m, KeyPress)] == [
        "a",
        "ctrl-c",
        "ctrl-s",
        "enter",
    ]


def test_the_escape_timeout_is_short() -> None:
    with create_pipe_input() as pipe:
        application, _host, _runtime = build_application(
            Typing().screen, input=pipe, output=DummyOutput(), theme=THEME
        )
    assert application.ttimeoutlen <= 0.1  # prompt_toolkit's default of 0.5 s feels like lag


def _with_input_open(typing: Typing, keys: str) -> list[object]:
    """How ``typing`` ended after ``keys``, sent once its first frame is up, the input left open."""
    recorder = Recorder()
    with _threaded(typing, recorder.output) as (pipe, thread, outcome):
        _wait_for(lambda: "typed:" in recorder.text(), what="the first frame")
        pipe.send_text(keys)
        thread.join(timeout=5)
    return outcome


def test_an_unhandled_escape_cancels_with_the_input_still_open() -> None:
    # Only the escape timeout tells a lone escape from a sequence; it is short (see
    # test_the_escape_timeout_is_short), and no binding holds the key back for longer.
    assert _with_input_open(Typing(), ESC) == [Cancel()]


@pytest.mark.parametrize(
    ("chord", "name"),
    [
        ("\x1bb", "ctrl-left"),  # alt-b
        ("\x1bf", "ctrl-right"),  # alt-f
        ("\x1b[1;3D", "ctrl-left"),  # alt-left
        ("\x1b[1;3C", "ctrl-right"),  # alt-right
        ("\x1b\x1b[D", "ctrl-left"),  # alt-left, as a terminal that prefixes meta with esc sends it
        ("\x1b\x7f", "ctrl-w"),  # alt-backspace
        ("\x1bd", "ctrl-delete"),  # alt-d
        ("\x1b[3;3~", "ctrl-delete"),  # alt-delete
    ],
)
def test_a_meta_chord_is_the_word_key_it_stands_for_never_an_escape(chord: str, name: str) -> None:
    typing = Typing()
    assert _run(typing, "hi" + chord + "X" + ENTER) == Quit("hiX")
    assert _key_names(typing) == ["h", "i", name, "X", "enter"]


@pytest.mark.parametrize(
    "sequence",
    [
        "\x1bq",  # alt-q: a chord nothing knows
        "\x1b\r",  # alt-enter
        "\x1b[1;3A",  # alt-up
        "\x1b[13;2u",  # shift-enter, as the kitty keyboard protocol sends it
        "\x1b[57358u",
        "\x1bOM",  # the keypad's enter in application mode
        "\x1bOx",
        "\x1b[I",  # the terminal gained focus
        "\x1b[O",  # ... and lost it
        "\x1b[?1;2c",  # a device-attributes reply
        "\x1b\x1bq",  # a chord behind an escape read with it: neither is the esc key
    ],
)
def test_an_escape_sequence_nothing_knows_is_swallowed_whole(sequence: str) -> None:
    typing = Typing()
    assert _run(typing, "hi" + sequence + "X" + ENTER) == Quit("hiX")
    assert _key_names(typing) == ["h", "i", "X", "enter"]


def test_a_lone_escape_read_with_a_cursor_report_is_still_an_escape() -> None:
    # An inline screen asks the terminal where the cursor is; its reply is no key.
    assert _with_input_open(Typing(), ESC + "\x1b[2;5R") == [Cancel()]


def test_escape_twice_is_escape_not_a_chord() -> None:
    def count(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if message == KeyPress("esc"):
            return replace(model, text=model.text + "!"), []
        return None

    typing = Typing(extra=count)
    with _threaded(typing) as (pipe, thread, outcome):
        pipe.send_text(ESC + ESC)
        _wait_for(lambda: KeyPress("esc") in typing.seen, what="the escape")
        time.sleep(3 * terminal._ESCAPE_TIMEOUT)  # the second waits for the escape timeout
        pipe.send_text(ENTER)
        thread.join(timeout=5)
    assert outcome and isinstance(outcome[0], Quit)
    assert set(outcome[0].result) == {"!"}
    assert "esc" in _key_names(typing)


def test_an_unhandled_ctrl_c_key_cancels_as_an_interrupt() -> None:
    assert _run(Typing(), "\x03") == Cancel(interrupted=True)


def _a_job_child_that_ignores_sigint(tmp_path: Path) -> list[ProcessResult]:
    """Start, on a worker thread, a child that ignores SIGINT; return once it does.

    A SIGTERM makes it write ``got-sigterm`` and exit, so a test sees which signal came.
    """
    ready, term = tmp_path / "ready", tmp_path / "got-sigterm"
    ignores = (
        "import signal, sys, time; signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        f"def term(*_):\n    open({str(term)!r}, 'w').close(); sys.exit(1)\n"
        "signal.signal(signal.SIGTERM, term)\n"
        f"open({str(ready)!r}, 'w').close(); time.sleep(60)"
    )
    results: list[ProcessResult] = []
    threading.Thread(
        target=lambda: results.append(run_process([sys.executable, "-c", ignores], timeout=60)),
        daemon=True,
    ).start()
    deadline = time.monotonic() + 10
    while not ready.exists():
        assert time.monotonic() < deadline, "the child never got ready"
        time.sleep(0.01)
    return results


def _ended(results: list[ProcessResult]) -> list[str]:
    deadline = time.monotonic() + 10
    while not results and time.monotonic() < deadline:
        time.sleep(0.01)
    return [result.ended for result in results]


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_ctrl_c_at_a_screen_reaches_child_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # prompt_toolkit replaces untaped's signal handling while a screen runs: the
    # screen hands the interrupt on, so a child that ignores SIGINT is still stopped.
    monkeypatch.setattr(_process_groups, "GRACE_S", 0.3)
    results = _a_job_child_that_ignores_sigint(tmp_path)

    assert _run(Typing(), "\x03") == Cancel(interrupted=True)

    assert _ended(results) == ["stopped"]
    assert not (tmp_path / "got-sigterm").exists()  # SIGINT, then SIGKILL


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.parametrize("sig", ["SIGINT", "SIGTERM"])
def test_an_external_signal_at_a_screen_reaches_child_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sig: str
) -> None:
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("only the main thread handles signals")
    monkeypatch.setattr(_process_groups, "GRACE_S", 0.3)
    results = _a_job_child_that_ignores_sigint(tmp_path)

    def send(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if message == KeyPress("x"):
            return model, [Cmd(lambda: os.kill(os.getpid(), getattr(signal, sig)))]
        return None

    with pytest.raises(KeyboardInterrupt):
        _run(Typing(extra=send), "x", close=False)

    assert _ended(results) == ["stopped"]
    assert (tmp_path / "got-sigterm").exists() == (sig == "SIGTERM")  # the screen's own signal


def test_a_named_key_is_not_held_back_waiting_for_a_longer_sequence() -> None:
    # prompt_toolkit holds a key back for its one-second key timeout while an active
    # binding starts with it and goes on. None may (its emacs chords like ctrl-c ">" are
    # inactive without a focused buffer): a chord added later must not make esc or ctrl-c
    # lag. Asked of prompt_toolkit's own rule rather than timed, so a loaded machine can't fail it.
    with create_pipe_input() as pipe:
        application, _host, _runtime = build_application(
            Typing().screen, input=pipe, output=DummyOutput(), theme=THEME
        )
    named = {
        binding.keys[0]
        for binding in application.key_bindings.bindings
        if len(binding.keys) == 1 and binding.keys[0] is not Keys.Any
    }
    assert Keys.ControlC in named and Keys.Escape in named
    with set_app(application):
        held = [
            key
            for key in named
            if application.key_processor._is_prefix_of_longer_match([PtkKeyPress(key)])
        ]
    assert held == []


def test_ctrl_c_with_the_input_still_open_cancels_as_an_interrupt() -> None:
    assert _with_input_open(Typing(), "\x03") == [Cancel(interrupted=True)]


def test_closed_input_raises_eof() -> None:
    with pytest.raises(EOFError):
        _run(Typing(), "abc")


@pytest.mark.skipif(sys.platform == "win32", reason="SIGINT handling is not available here")
def test_an_external_sigint_interrupts() -> None:
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("prompt_toolkit handles SIGINT only on the main thread")

    def interrupt(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if message == KeyPress("x"):
            return model, [
                Cmd(lambda: os.kill(os.getpid(), signal.SIGINT))
            ]  # what `kill -INT` does
        return None

    with pytest.raises(KeyboardInterrupt):
        _run(Typing(extra=interrupt), "x", close=False)


def test_the_sigint_binding_exits_with_keyboard_interrupt() -> None:
    typing = Typing()
    with create_pipe_input() as pipe:
        application, host, runtime = build_application(
            typing.screen, input=pipe, output=DummyOutput(), theme=THEME
        )

        def start() -> None:
            host.bind_loop()
            host.apply(runtime.start)
            application.key_processor.send_sigint()

        with pytest.raises(KeyboardInterrupt):
            application.run(pre_run=start)


def test_a_sigint_while_a_suspend_command_has_the_terminal_is_the_ctrl_c_key() -> None:
    # With the screen left the terminal is the shell's, where ctrl-c is a signal, not a key.
    loop: list[asyncio.AbstractEventLoop] = []
    decided = threading.Event()

    def suspended() -> object:
        loop[0].call_soon_threadsafe(application.key_processor.send_sigint)  # as SIGINT does
        decided.wait(timeout=2)  # the screen hears of it while the command still runs
        return None

    def on_message(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if message == KeyPress("s"):
            return model, [Cmd(suspended, suspend=True, name="suspended")]
        decided.set()
        return None

    typing = Typing(extra=on_message)
    with create_pipe_input() as pipe:
        application, host, runtime = build_application(
            typing.screen, input=pipe, output=DummyOutput(), theme=THEME
        )

        def start() -> None:
            host.bind_loop()
            loop.append(asyncio.get_running_loop())
            host.apply(runtime.start)

        pipe.send_text("s")
        outcome = application.run(pre_run=start)

    # The screen decides, as for the key: here nothing handles it, so it cancels (exit 130).
    assert outcome == Cancel(interrupted=True)
    assert host.suspended is False


def test_a_screen_that_raises_ends_the_run_with_its_error() -> None:
    def explode(_model: Model, message: object) -> None:
        if message == KeyPress("x"):
            raise RuntimeError("update blew up")

    with pytest.raises(RuntimeError, match="update blew up"):
        _run(Typing(extra=explode), "x", close=False)


def test_a_view_that_raises_ends_the_run_with_its_error() -> None:
    def view(_model: Model, _frame: Frame) -> str:
        raise RuntimeError("view blew up")

    typing = Typing()
    screen = replace(typing.screen, view=view)
    with create_pipe_input() as pipe, pytest.raises(RuntimeError, match="view blew up"):
        run_terminal_screen(screen, input=pipe, output=DummyOutput(), theme=THEME)


def test_full_enters_and_leaves_the_alternate_screen_and_inline_does_not() -> None:
    full, inline = Recorder(), Recorder()
    _run(Typing(layout="full"), "x" + ENTER, output=full.output)
    _run(Typing(layout="inline"), "x" + ENTER, output=inline.output)
    assert ALT_SCREEN_ON in full.text()
    assert ALT_SCREEN_OFF in full.text()
    assert full.text().index(ALT_SCREEN_ON) < full.text().index(ALT_SCREEN_OFF)
    assert "?1049" not in inline.text()


def test_the_view_is_painted_at_the_terminal_size() -> None:
    recorder = Recorder(size=(40, 6))
    _run(Typing(), "ab" + ENTER, output=recorder.output)
    assert "typed:" in recorder.text()
    assert "esc" in recorder.text()  # the pinned footer is on the screen


def test_a_resize_reaches_the_screen() -> None:
    recorder = Recorder(size=(80, 24))

    def quit_on_resize(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if isinstance(message, Resize):
            return model, [Cmd.send(Quit(f"{message.width}x{message.height}"))]
        return None

    typing = Typing(extra=quit_on_resize)
    with _threaded(typing, recorder.output) as (pipe, thread, outcome):
        _wait_for(lambda: "typed:" in recorder.text(), what="the first frame")
        recorder.size = Size(rows=10, columns=50)
        pipe.send_text("x")  # any key repaints, and the repaint sees the new size
        thread.join(timeout=3)
        assert outcome == [Quit("50x10")]


# --- one colour depth -------------------------------------------------------------

DEPTHS = [
    ({"COLORTERM": "truecolor"}, ColorDepth.DEPTH_24_BIT, "38;2;"),
    ({"TERM": "xterm-256color"}, ColorDepth.DEPTH_8_BIT, "38;5;"),
    ({"TERM": "xterm"}, ColorDepth.DEPTH_4_BIT, ""),
    ({"NO_COLOR": "1", "COLORTERM": "truecolor"}, ColorDepth.DEPTH_1_BIT, ""),
]


def _painted(environ: dict[str, str], style: str) -> tuple[ColorDepth, str]:
    """The application's colour depth and the raw ANSI its control paints for ``style``."""
    from rich.text import Text

    screen: Screen[None, None] = Screen(
        init=lambda: (None, []),
        update=lambda model, message: (model, []),
        view=lambda model, frame: Text("sample", style=style),
        title="Colour",
        command="untaped colour",
        alternative="untaped colour --format json",
    )
    with create_pipe_input() as pipe:
        application, _host, runtime = build_application(
            screen, input=pipe, output=DummyOutput(), theme=THEME, environ=environ
        )
        runtime.start()
        control = application.layout.current_control
        text = control.text()  # type: ignore[attr-defined]
        assert isinstance(text, ANSI)
        return application.color_depth, text.value


@pytest.mark.parametrize("index", range(len(DEPTHS)))
def test_color_depth_reaches_rich_and_prompt_toolkit(index: int) -> None:
    environ, depth, rich_code = DEPTHS[index]
    # Rich caches a Style's codes at first use, so every case gets a style of its own.
    style = f"#1{index}2030"
    application_depth, whole = _painted(environ, style)
    ansi = whole.split("\n")[0]  # the sample row; the footer's styles were cached by other tests
    assert application_depth is depth
    if rich_code:
        assert rich_code in ansi
    elif depth is ColorDepth.DEPTH_4_BIT:
        assert "38;2;" not in ansi
        assert "38;5;" not in ansi
        assert "\x1b[3" in ansi or "\x1b[9" in ansi
    else:
        assert "38;" not in ansi


def test_no_color_keeps_bold() -> None:
    _depth, whole = _painted({"NO_COLOR": "1"}, "bold #4a5b6c")
    ansi = whole.split("\n")[0]
    assert "\x1b[1m" in ansi
    assert "38;" not in ansi
    recorder = Recorder()
    no_color = {"NO_COLOR": "1"}
    typing = Typing()
    with create_pipe_input() as pipe:
        pipe.send_text(ENTER)
        run_terminal_screen(
            typing.screen, input=pipe, output=recorder.output, theme=THEME, environ=no_color
        )
    assert ";1m" in recorder.text() or "[1m" in recorder.text()  # the footer keys are bold
    assert "38;" not in recorder.text()


def _control_text(screen: Screen[object, object], environ: dict[str, str]) -> str:
    """The raw ANSI the application's own control paints for ``screen`` (the adapter's path)."""
    with create_pipe_input() as pipe:
        application, _host, runtime = build_application(
            screen, input=pipe, output=DummyOutput(), theme=THEME, environ=environ
        )
        runtime.start()
        text = application.layout.current_control.text()  # type: ignore[attr-defined]
        assert isinstance(text, ANSI)
        return text.value


def test_a_view_string_is_literal_text_through_the_adapter() -> None:
    """Markup, emoji and highlight stay off on the adapter's own console, not only the driver's."""
    text = "[WIP] fix [/] :smile: 42 https://example.com"
    screen: Screen[None, None] = Screen(
        init=lambda: (None, []),
        update=lambda model, message: (model, []),
        view=lambda model, frame: text,
        title="Literal",
        command="untaped literal",
        alternative="untaped literal --format json",
    )
    painted = _control_text(screen, {"TERM": "xterm-256color"})  # type: ignore[arg-type]
    assert text in painted  # no escapes inside it: no highlight, no markup, no emoji


def test_the_first_frame_after_a_resize_is_painted_at_the_new_size() -> None:
    """Not one frame at the old size until the ``Resize`` message gets through."""
    recorder = Recorder(size=(80, 24))
    screen: Screen[None, None] = Screen(
        init=lambda: (None, []),
        update=lambda model, message: (model, []),  # ignores Resize: only the paint can know
        view=lambda model, frame: f"size {frame.width}x{frame.height}",
        title="Size",
        command="untaped size",
        alternative="untaped size --format json",
    )
    with create_pipe_input() as pipe:
        application, _host, runtime = build_application(
            screen, input=pipe, output=recorder.output, theme=THEME, environ={}
        )
        runtime.start()
        control = application.layout.current_control
        assert "size 80x23" in control.text().value  # type: ignore[attr-defined]
        recorder.size = Size(rows=10, columns=50)

        async def repaint() -> str:
            frame: str = control.text().value  # type: ignore[attr-defined]
            return frame

        assert "size 50x9" in asyncio.run(repaint())
        assert runtime.size == (50, 10)


def test_the_console_that_paints_has_the_terminal_size_after_a_resize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sizes: list[tuple[int, int]] = []
    real = terminal.capture_console

    def spy(width: int, height: int, **kwargs: Any) -> Any:
        sizes.append((width, height))
        return real(width, height, **kwargs)

    monkeypatch.setattr(terminal, "capture_console", spy)
    recorder = Recorder(size=(80, 24))
    typing = Typing()
    with create_pipe_input() as pipe:
        application, _host, runtime = build_application(
            typing.screen, input=pipe, output=recorder.output, theme=THEME, environ={}
        )
        runtime.start()
        control = application.layout.current_control
        control.text()  # type: ignore[attr-defined]
        assert sizes[-1] == (80, 24)
        recorder.size = Size(rows=10, columns=50)

        async def repaint() -> None:
            control.text()  # type: ignore[attr-defined]

        asyncio.run(repaint())
    assert sizes[-1] == (50, 10)


def test_an_inline_screen_erases_itself_and_a_full_one_owns_the_screen() -> None:
    with create_pipe_input() as pipe:
        inline, _, _ = build_application(
            Typing(layout="inline").screen, input=pipe, output=DummyOutput(), theme=THEME
        )
        full, _, _ = build_application(
            Typing(layout="full").screen, input=pipe, output=DummyOutput(), theme=THEME
        )
    assert (inline.erase_when_done, inline.full_screen) == (True, False)
    assert (full.erase_when_done, full.full_screen) == (False, True)


# --- commands ---------------------------------------------------------------------


def test_a_write_command_survives_quit() -> None:
    release = threading.Event()
    started = threading.Event()
    finished = threading.Event()

    daemon: list[bool] = []

    def write() -> object:
        daemon.append(threading.current_thread().daemon)
        started.set()
        assert release.wait(timeout=5)
        finished.set()
        return None

    def on_key(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if message == KeyPress("w"):
            return model, [Cmd(write, write=True, name="write")]
        return None

    recorder = Recorder()
    typing = Typing(extra=on_key)
    with _threaded(typing, recorder.output) as (pipe, thread, outcome):
        pipe.send_text("w")
        assert started.wait(timeout=5)
        pipe.send_text(ESC)  # back, unhandled: the screen quits while the write runs
        _wait_for(lambda: "saving…" in recorder.text(), what="the saving footer")
        assert thread.is_alive()
        assert not finished.is_set()
        release.set()
        thread.join(timeout=5)
        assert finished.is_set()
        assert outcome == [Cancel()]
    assert daemon == [False]  # the interpreter must not kill a write half-way


def test_a_suspend_command_runs_with_the_screen_left() -> None:
    recorder = Recorder()
    seen: dict[str, object] = {}

    def suspended() -> object:
        seen["screen_left"] = recorder.text().endswith(ALT_SCREEN_OFF) or (
            ALT_SCREEN_OFF in recorder.text()
        )
        seen["thread"] = threading.current_thread().name
        return Late()

    def on_message(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if message == KeyPress("s"):
            return model, [Cmd(suspended, suspend=True, name="suspended")]
        if isinstance(message, Late):
            return replace(model, text="resumed"), []
        return None

    typing = Typing(extra=on_message)
    with _threaded(typing, recorder.output) as (pipe, thread, outcome):
        pipe.send_text("s")
        _wait_for(lambda: recorder.text().count(ALT_SCREEN_ON) >= 2, what="the screen to return")
        _wait_for(lambda: "resumed" in recorder.text(), what="the command's message on screen")
        pipe.send_text(ENTER)
        thread.join(timeout=5)
        assert outcome == [Quit("resumed")]
    assert seen["screen_left"] is True
    assert seen["thread"] != "test-screen"  # run_in_terminal(in_executor=True)


def test_a_late_background_result_after_quit_is_ignored() -> None:
    release = threading.Event()
    done = threading.Event()

    daemon: list[bool] = []

    def slow() -> object:
        daemon.append(threading.current_thread().daemon)
        assert release.wait(timeout=5)
        done.set()
        return Late()

    def on_key(model: Model, message: object) -> tuple[Model, list[Cmd]] | None:
        if message == KeyPress("b"):
            return model, [Cmd(slow, name="slow")]
        return None

    typing = Typing(extra=on_key)
    outcome = _run(typing, "b" + ENTER, close=False)
    assert outcome == Quit("")  # quit did not wait for the command
    _wait_for(lambda: bool(daemon), what="the command to start")
    assert daemon == [True]  # a background command never keeps the interpreter alive
    release.set()
    assert done.wait(timeout=5)
    time.sleep(0.05)  # the result has nowhere to go: no error, no delivery
    assert Late() not in typing.seen


def test_updates_run_on_the_event_loop_thread() -> None:
    typing = Typing()
    _run(typing, "ab" + ENTER)
    assert len(set(typing.threads)) == 1


def test_a_host_that_is_not_running_ignores_calls() -> None:
    host = TerminalHost()
    ran: list[str] = []
    host.post(lambda: ran.append("post"))  # no loop yet: nowhere to run it
    host.spawn(lambda: ran.append("suspend"), kind="suspend")
    host.redraw()
    host.finish()
    assert ran == []


def test_the_host_finishes_the_application_once() -> None:
    typing = Typing()
    with create_pipe_input() as pipe:
        application, host, runtime = build_application(
            typing.screen, input=pipe, output=DummyOutput(), theme=THEME
        )

        def start() -> None:
            host.bind_loop()
            host.apply(runtime.start)
            runtime.outcome = Quit("done")
            host.finish()
            host.finish()  # a second finish must not try to exit again

        assert application.run(pre_run=start) == Quit("done")


# --- termination signals ----------------------------------------------------------

_TERMINATING = [
    sig for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)) if sig
]
posix_signals = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")


def _guard(number: int, _frame: object) -> None:  # pragma: no cover - must never run
    raise AssertionError(f"signal {number} reached the handler installed before the screen")


@pytest.fixture
def termination_installs(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """The termination signals the adapter tries to handle; every one starts as ``_guard``."""
    attempts: list[int] = []
    real = asyncio.AbstractEventLoop.add_signal_handler

    def spy(self: Any, sig: int, *args: Any) -> None:
        if sig in _TERMINATING:
            attempts.append(sig)
            raise RuntimeError("recorded")  # keep the test's own handlers out of it
        real(self, sig, *args)

    previous = {sig: signal.signal(sig, _guard) for sig in _TERMINATING}
    monkeypatch.setattr(type(asyncio.new_event_loop()), "add_signal_handler", spy)
    try:
        yield attempts
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@posix_signals
@pytest.mark.parametrize("error", [NotImplementedError, RuntimeError, ValueError])
def test_a_loop_that_cannot_install_a_signal_handler_still_runs_the_screen(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signal handlers are installed on the main thread only")
    previous = {sig: signal.signal(sig, _guard) for sig in _TERMINATING}
    real = type(asyncio.new_event_loop()).add_signal_handler
    attempts: list[int] = []

    def refuse(self: Any, sig: int, *args: Any) -> None:
        if sig not in _TERMINATING:
            real(self, sig, *args)
            return
        attempts.append(sig)
        raise error("no signal handlers here")

    monkeypatch.setattr(type(asyncio.new_event_loop()), "add_signal_handler", refuse)
    try:
        assert _run(Typing(), "ok" + ENTER) == Quit("ok")
        assert attempts == _TERMINATING
        assert {sig: signal.getsignal(sig) for sig in _TERMINATING} == dict.fromkeys(
            _TERMINATING, _guard
        )
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@posix_signals
def test_no_termination_handler_is_installed_off_the_main_thread(
    termination_installs: list[int],
) -> None:
    typing = Typing()
    with _threaded(typing) as (pipe, thread, outcome):
        pipe.send_text("ok" + ENTER)
        thread.join(timeout=3)
        assert outcome == [Quit("ok")]
    assert termination_installs == []  # not even tried
    assert all(signal.getsignal(sig) is _guard for sig in _TERMINATING)


@posix_signals
def test_a_signal_ignored_on_purpose_stays_ignored() -> None:
    """Under ``nohup`` SIGHUP is ``SIG_IGN``; the screen must not start reacting to it."""
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signal handlers are installed on the main thread only")
    ignored = _TERMINATING[0]
    previous = {sig: signal.signal(sig, _guard) for sig in _TERMINATING}
    signal.signal(ignored, signal.SIG_IGN)
    attempts: list[int] = []
    cls = type(asyncio.new_event_loop())
    real = cls.add_signal_handler

    def spy(self: Any, sig: int, *args: Any) -> None:
        attempts.append(sig)
        real(self, sig, *args)

    mp = pytest.MonkeyPatch()
    mp.setattr(cls, "add_signal_handler", spy)
    try:
        assert _run(Typing(), "ok" + ENTER) == Quit("ok")
        assert ignored not in attempts
        assert signal.getsignal(ignored) is signal.SIG_IGN
        for sig in _TERMINATING[1:]:
            assert sig in attempts  # the others are still handled
            assert signal.getsignal(sig) is _guard  # and put back
    finally:
        mp.undo()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


_SPAWNED_IN: contextvars.ContextVar[str] = contextvars.ContextVar("spawned_in", default="none")


@pytest.mark.parametrize("kind", ["background", "write"])
def test_a_spawned_job_runs_in_its_spawners_context(kind: Any) -> None:
    """A job writes to the run that started it, so its thread copies the context."""
    seen: list[str] = []
    done = threading.Event()
    token = _SPAWNED_IN.set("the run")
    try:
        terminal.TerminalHost().spawn(
            lambda: (seen.append(_SPAWNED_IN.get()), done.set()), kind=kind
        )
        assert done.wait(10)
    finally:
        _SPAWNED_IN.reset(token)
    assert seen == ["the run"]
