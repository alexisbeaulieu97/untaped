"""The terminal adapter: the one module that imports prompt_toolkit.

It runs a screen's :class:`~untaped.screen.runtime.Runtime` in a
prompt_toolkit ``Application``: key presses become ``KeyPress`` and ``Paste``
messages, the runtime's Rich renderable is painted through one capture console
(ANSI in a ``FormattedTextControl``), and commands run on threads that post
their messages back to the event loop. A SIGTERM or SIGHUP ends the screen like an
exception, so the terminal is restored before the process exits. An escape is the
esc key only when nothing was read with it: one that starts a sequence is a Meta
(alt) chord, which becomes the word key it stands for, or a sequence nothing
here knows, which is dropped whole and never read as esc plus typed text. prompt_toolkit
replaces untaped's own signal handling while a screen runs, so an interrupt
that ends a screen is handed on to child processes here. Nothing else in the workspace may
import prompt_toolkit (``tests/repo/test_terminal_boundary.py`` and the
``terminal-boundary`` convention check), so a different terminal library can
replace this module without touching a screen.

The adapter enters the alternate screen only for a ``full`` layout; an
``inline`` screen draws below the cursor and erases itself when done. Colour is
decided once (:func:`~untaped.screen.color.detect_color`) and passed to both
Rich and ``Application(color_depth=...)``. A ``suspend`` command leaves the
screen through ``run_in_terminal``, so the command gets the real terminal.
There the ctrl-c key is a SIGINT, not a key press, so one that arrives while
such a command runs is given to the screen as that key: the screen ends as
it does for ctrl-c anywhere else, with its result.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
import signal
import threading
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from typing import Any, TextIO

from prompt_toolkit.application import Application, run_in_terminal
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.input import Input
from prompt_toolkit.input.defaults import create_input
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.key_binding.key_processor import KeyPress as PtkKeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import ColorDepth, Output
from prompt_toolkit.output.defaults import create_output

from untaped.screen.color import ColorMode, detect_color, ptk_depth_name, rich_system
from untaped.screen.core import Cancel, KeyPress, Paste, Quit, Resize, Screen, is_text
from untaped.screen.runtime import CmdKind, Runtime, capture_console
from untaped.sdk._process_groups import ending
from untaped.sdk._theme import ThemeSpec

__all__ = ["TerminalHost", "build_application", "run_screen_on", "run_terminal_screen"]

type Outcome[R] = Quit[R] | Cancel

#: prompt_toolkit key name -> the name a ``KeyPress`` message carries (escape is not
#: here: what it means depends on what was read with it, see :func:`_after_escape`).
_KEYS: dict[str, str] = {
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "home": "home",
    "end": "end",
    "pageup": "pageup",
    "pagedown": "pagedown",
    "tab": "tab",
    "s-tab": "shift-tab",
    "enter": "enter",
    "backspace": "backspace",
    "delete": "delete",
    "c-left": "ctrl-left",
    "c-right": "ctrl-right",
    "c-delete": "ctrl-delete",
    "c-a": "ctrl-a",
    "c-e": "ctrl-e",
    "c-k": "ctrl-k",
    "c-u": "ctrl-u",
    "c-w": "ctrl-w",
    "c-s": "ctrl-s",
    "c-c": "ctrl-c",
    "c-d": "ctrl-d",
    "c-r": "ctrl-r",
}

#: The key read right after an escape (a Meta chord, alt held down) -> the key that does
#: the same in a text line. Terminals disagree on what alt-left sends, and some send
#: alt-b for it, so the chords arrive under one name each.
_META: dict[str, str] = {
    "b": "ctrl-left",
    "f": "ctrl-right",
    "d": "ctrl-delete",
    "left": "ctrl-left",
    "right": "ctrl-right",
    "delete": "ctrl-delete",
    "c-h": "ctrl-w",  # alt-backspace
}

#: How long prompt_toolkit waits to tell a lone escape key from an escape sequence.
_ESCAPE_TIMEOUT = 0.05


class TerminalHost:
    """The :class:`~untaped.screen.runtime.Host` for a prompt_toolkit application.

    Background and write commands run on their own threads (a write thread is
    not a daemon, so the interpreter cannot kill it half-way); a suspend
    command runs through ``run_in_terminal``, and ``suspended`` says one has
    the terminal. Calls from those threads reach
    the loop thread through ``call_soon_threadsafe``. :func:`build_application`
    attaches ``app`` and ``apply``; the loop is captured when the app starts.
    """

    def __init__(self) -> None:
        self.app: Application[Any] | None = None
        self.apply: Callable[[Callable[[], None]], None] = lambda call: call()
        self.outcome: Callable[[], object] = lambda: None
        self.suspended = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._context: contextvars.Context | None = None
        self._finished = False

    def bind_loop(self) -> None:
        """Remember the running loop and the application's context (call from ``pre_run``)."""
        self._loop = asyncio.get_running_loop()
        self._context = self.app.context if self.app is not None else None

    def spawn(self, job: Callable[[], None], *, kind: CmdKind) -> None:
        if kind == "suspend":
            self._call_soon(lambda: asyncio.ensure_future(self._leave_for(job)))
            return
        threading.Thread(  # the job writes to the run that spawned it
            target=contextvars.copy_context().run,
            args=(job,),
            daemon=kind == "background",
            name=f"untaped-screen-{kind}",
        ).start()

    async def _leave_for(self, job: Callable[[], None]) -> None:
        """Run ``job`` with the screen left and the terminal as the shell has it."""
        self.suspended = True
        try:
            await run_in_terminal(job, in_executor=True)
        finally:
            self.suspended = False

    def post(self, call: Callable[[], None]) -> None:
        self._call_soon(lambda: self.apply(call))

    def redraw(self) -> None:
        if self.app is not None:
            self.app.invalidate()

    def finish(self) -> None:
        if self._finished or self.app is None or self.app.is_done:
            return
        self._finished = True
        self.app.exit(result=self.outcome())

    def _call_soon(self, call: Callable[[], object]) -> None:
        loop = self._loop
        if loop is None:
            return
        # The loop is closed once the screen ended; a late result has nowhere to go.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(call, context=self._context)


def build_application[M, R](
    screen: Screen[M, R],
    *,
    input: Input,
    output: Output,
    theme: ThemeSpec,
    environ: Mapping[str, str] | None = None,
) -> tuple[Application[Outcome[R]], TerminalHost, Runtime[M, R]]:
    """The application, its host and its runtime for ``screen``, not yet running.

    Split from :func:`run_terminal_screen` so tests can look at what was built
    (the colour depth, the layout) and drive the application themselves.
    """
    mode = detect_color(os.environ if environ is None else environ)
    host = TerminalHost()
    size = output.get_size()
    runtime = Runtime(screen, host, theme=theme, size=(size.columns, size.rows))
    host.outcome = lambda: runtime.outcome

    def fail(error: BaseException) -> None:
        # A screen that raises must not leave prompt_toolkit's "press ENTER" handler in charge.
        if not application.is_done:
            application.exit(exception=error)

    def apply(call: Callable[[], None]) -> None:
        try:
            call()
        except Exception as error:
            fail(error)

    def send(message: object) -> None:
        apply(lambda: runtime.send(message))

    def draw() -> Any:
        try:
            return _paint(runtime, application.output, mode, send)
        except Exception as error:
            fail(error)
            return ""

    def interrupted() -> None:
        # While a suspend command has the terminal, ctrl-c is a signal there, not a key
        # press: it is still that key, and the screen says what it ends with.
        if host.suspended:
            send(KeyPress("ctrl-c"))
        else:
            _interrupt(application)

    control = FormattedTextControl(draw, focusable=True, show_cursor=False)
    inline = screen.layout == "inline"
    application: Application[Outcome[R]] = Application(
        layout=Layout(Window(control, dont_extend_height=inline, always_hide_cursor=True)),
        key_bindings=_bindings(on_sigint=interrupted, send=send),
        full_screen=not inline,
        erase_when_done=inline,
        mouse_support=False,
        color_depth=ColorDepth[ptk_depth_name(mode)],
        input=input,
        output=output,
    )
    application.ttimeoutlen = (
        _ESCAPE_TIMEOUT  # esc reacts at once instead of waiting for a sequence
    )
    host.app = application
    host.apply = apply
    return application, host, runtime


def run_terminal_screen[M, R](
    screen: Screen[M, R],
    *,
    input: Input,
    output: Output,
    theme: ThemeSpec,
    environ: Mapping[str, str] | None = None,
) -> Outcome[R]:
    """Run ``screen`` on ``input`` and ``output`` and return how it ended.

    Raises ``KeyboardInterrupt`` for an external SIGINT, SIGTERM or SIGHUP
    (as untaped's own handler does; a SIGINT while a suspend command has the
    terminal is the ctrl-c key instead), ``EOFError`` when the input closes, and
    whatever a screen's own code raised. The terminal is restored in every
    case. An interrupt (the ctrl-c key included) reaches every child process
    as untaped's own signal handling would pass it on.
    """
    application, host, runtime = build_application(
        screen, input=input, output=output, theme=theme, environ=environ
    )

    with _exit_on_termination() as watch:

        def start() -> None:
            host.bind_loop()
            watch(application)
            host.apply(runtime.start)

        try:
            outcome = application.run(pre_run=start)
        except KeyboardInterrupt:
            ending(signal.SIGINT)  # a no-op for the groups SIGTERM or SIGHUP reached already
            raise
    if isinstance(outcome, Cancel) and outcome.interrupted:  # the ctrl-c key
        ending(signal.SIGINT)
    return outcome


def run_screen_on[M, R](
    screen: Screen[M, R], *, stdin: TextIO, stderr: TextIO, theme: ThemeSpec
) -> Outcome[R]:
    """:func:`run_terminal_screen` reading ``stdin`` and drawing on ``stderr``.

    The streams are the ones ``Terminal`` prompts on: the process's own, or
    the controlling terminal opened for the block.
    """
    return run_terminal_screen(
        screen, input=create_input(stdin), output=create_output(stderr), theme=theme
    )


def _paint[M, R](
    runtime: Runtime[M, R], output: Output, mode: ColorMode, send: Callable[[object], None]
) -> ANSI:
    """The runtime's frame as ANSI at the terminal's current size."""
    terminal = output.get_size()
    size = (terminal.columns, terminal.rows)
    if size != runtime.size:
        # Draw at the new size now; the message tells the screen once draw is over.
        runtime.size = size
        asyncio.get_running_loop().call_soon(send, Resize(*size))
    console = capture_console(
        size[0], size[1], color_system=rich_system(mode), no_color=mode.no_color
    )
    console.print(runtime.renderable(), end="")
    text: str = console.file.getvalue()  # type: ignore[attr-defined]
    return ANSI(text)


#: The signals that end the process without a key press: ``kill`` and a closing terminal.
_TERMINATION = tuple(
    sig for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)) if sig
)


@contextlib.contextmanager
def _exit_on_termination() -> Iterator[Callable[[Application[Any]], None]]:
    """Yield a function that makes SIGTERM and SIGHUP end an application, then undo it.

    Left to the default action, those signals kill the process with the terminal
    still in the alternate screen and raw mode. The handler instead exits the
    application with the interrupt untaped raises for them, so prompt_toolkit restores the
    terminal on the way out; the handlers installed before are put back after.
    Only the main thread can handle signals, and a signal ignored on purpose
    (``nohup``) stays ignored; in either case this does nothing.
    """
    previous: dict[signal.Signals, Any] = {}

    def watch(application: Application[Any]) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        loop = asyncio.get_running_loop()
        for sig in _TERMINATION:
            before = signal.getsignal(sig)
            if before is signal.SIG_IGN:
                continue  # ignored on purpose (nohup): keep it ignored
            try:
                loop.add_signal_handler(sig, _terminate, application, sig)
            except NotImplementedError, RuntimeError, ValueError:
                continue  # no signal handlers on this platform or loop
            previous[sig] = before

    try:
        yield watch
    finally:
        for sig, before in previous.items():
            if before is not None:  # None: installed outside Python; nothing to put back
                signal.signal(sig, before)


def _terminate(application: Application[Any], sig: signal.Signals) -> None:
    ending(sig)
    if not application.is_done:
        application.exit(exception=KeyboardInterrupt())


def _interrupt(application: Application[Any]) -> None:
    """An external SIGINT (``kill -INT``): the ctrl-c *key* is a ``KeyPress`` message instead,
    also when it arrives as a signal because a suspend command has the terminal."""
    if not application.is_done:
        application.exit(exception=KeyboardInterrupt())


def _bindings(*, on_sigint: Callable[[], None], send: Callable[[object], None]) -> KeyBindings:
    bindings = KeyBindings()
    for ptk_key, name in _KEYS.items():
        bindings.add(ptk_key)(_named(send, name))
    bindings.add(Keys.Escape)(_escaped(send))

    def feed(text: str) -> None:
        for char in text:
            if is_text(char):
                send(KeyPress(char))

    @bindings.add(Keys.SIGINT)
    def _interrupted(_event: KeyPressEvent) -> None:
        on_sigint()

    @bindings.add(Keys.BracketedPaste)
    def _pasted(event: KeyPressEvent) -> None:
        # A terminal pastes a line break as a carriage return. Line breaks and tabs are
        # kept: what they mean in a field is the component's to say.
        lines = event.data.replace("\r\n", "\n").replace("\r", "\n")
        text = "".join(char for char in lines if char in "\n\t" or is_text(char))
        if text:
            send(Paste(text))

    @bindings.add(Keys.Any)
    def _typed(event: KeyPressEvent) -> None:
        if isinstance(event.key_sequence[0].key, Keys):
            return  # tail of an unbound escape sequence (F1, ...), not typed text
        feed(event.data)

    return bindings


def _after_escape(queue: deque[PtkKeyPress]) -> str | None:
    """The key an escape stands for, given the keys read with it and still waiting in ``queue``.

    A lone escape is the esc key: prompt_toolkit holds one back for the escape
    timeout, so anything that follows it here was sent with it. Then it starts a
    sequence, whose keys are taken off ``queue``: a Meta chord is the key in
    :data:`_META`, and anything else (another chord, a control or function
    sequence prompt_toolkit could not name) is nothing at all, ``None``.
    """
    following = next((press for press in queue if press.key != Keys.CPRResponse), None)
    if following is None:
        return "esc"
    if following.key == Keys.Escape:
        return None  # esc twice in one read: the second speaks for itself
    queue.remove(following)
    if isinstance(following.key, Keys):
        return _META.get(following.key.value)
    if following.key in ("[", "O"):  # a control (CSI) or function (SS3) sequence
        while queue and _in_range(queue[0], " ", "?"):  # its parameters
            queue.popleft()
        if queue and _in_range(queue[0], "@", "~"):  # its final character
            queue.popleft()
        return None
    return _META.get(following.key)


def _in_range(press: PtkKeyPress, first: str, last: str) -> bool:
    """Whether ``press`` is a typed character from ``first`` to ``last``."""
    return not isinstance(press.key, Keys) and len(press.key) == 1 and first <= press.key <= last


def _escaped(send: Callable[[object], None]) -> Callable[[KeyPressEvent], None]:
    def handler(event: KeyPressEvent) -> None:
        name = _after_escape(event.key_processor.input_queue)
        if name is not None:
            send(KeyPress(name))

    return handler


def _named(send: Callable[[object], None], name: str) -> Callable[[KeyPressEvent], None]:
    def handler(_event: KeyPressEvent) -> None:
        send(KeyPress(name))

    return handler
