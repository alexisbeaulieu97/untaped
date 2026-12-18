"""The screen contract: what a screen is, the messages it receives, the keys it shares.

This module owns the vocabulary every screen, component and driver shares:
:class:`Screen` (three pure functions plus declarations), :class:`Cmd` (work
that comes back as a message), :class:`Binding` and the shared keys,
:class:`Frame` (the theme tokens a view draws with) and :class:`Footer`.
It never imports prompt_toolkit, and it imports Rich only inside the methods
that need it (:meth:`Frame.box`, :class:`Footer`), so loading it stays cheap;
``RenderableType`` is a type-checking import. The runtime that executes a
screen is :mod:`untaped.screen.runtime`.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from untaped.runtime.theme import BUILTIN_THEMES, SCREEN_ROLE_NAMES, SYMBOL_NAMES
from untaped.sdk._theme import ThemeSpec
from untaped.sdk.marks import experimental

if TYPE_CHECKING:
    from rich.box import Box
    from rich.console import RenderableType
    from rich.text import Text

__all__ = [
    "FOOTER_KEPT",
    "KEY_NAMES",
    "SHARED_KEYS",
    "Activate",
    "Back",
    "Binding",
    "Cancel",
    "Cmd",
    "CmdError",
    "Footer",
    "Frame",
    "Help",
    "Interrupt",
    "KeyPress",
    "NextField",
    "Paste",
    "PrevField",
    "Quit",
    "Resize",
    "Screen",
    "SharedKey",
    "Submit",
    "is_inline",
    "is_key_name",
    "is_text",
    "key_label",
]

#: Key names a ``KeyPress`` message can carry besides a character of text (which is
#: its own name; the space bar is ``" "``).
KEY_NAMES: tuple[str, ...] = (
    "up",
    "down",
    "left",
    "right",
    "home",
    "end",
    "pageup",
    "pagedown",
    "tab",
    "shift-tab",
    "enter",
    "esc",
    "backspace",
    "delete",
    "ctrl-left",
    "ctrl-right",
    "ctrl-delete",
    "ctrl-a",
    "ctrl-e",
    "ctrl-k",
    "ctrl-u",
    "ctrl-w",
    "ctrl-s",
    "ctrl-c",
    "ctrl-d",
    "ctrl-r",
)


#: The Unicode categories that are not text: control characters, the line and paragraph
#: separators, and the halves of a surrogate pair.
_NOT_TEXT = frozenset({"Cc", "Zl", "Zp", "Cs"})


def is_text(char: str) -> bool:
    """Whether ``char`` is one character a text field keeps when it is typed or pasted.

    Anything but a control character is: ``str.isprintable`` would also refuse
    what is invisible alone and still part of the text, such as the zero-width
    joiner inside an emoji, the non-joiner between two Persian letters or a
    no-break space.
    """
    return len(char) == 1 and unicodedata.category(char) not in _NOT_TEXT


def is_key_name(name: str) -> bool:
    """Whether ``name`` can be a key: one of :data:`KEY_NAMES` or one character of text."""
    return name in KEY_NAMES or is_text(name)


def key_label(key: str) -> str:
    """How the footer and help overlay write ``key``: the space bar is ``space``, not blank."""
    return "space" if key == " " else key


# --- commands -----------------------------------------------------------------


@dataclass(frozen=True)
class _Send:
    """The function of an inline command: hands back its message without work."""

    message: object

    def __call__(self) -> object:
        return self.message


@experimental
@dataclass(frozen=True)
class Cmd:
    """Work a screen asks the runtime to do; its return value comes back as a message.

    ``fn`` takes no arguments and returns a message (or ``None``). It runs off
    the event loop with the context captured when the command was issued, and
    an exception it raises becomes a :class:`CmdError`. A plain command is
    abandoned when the screen quits; ``write=True`` runs to completion even
    then; ``suspend=True`` runs with the screen left and the real terminal
    (``write`` and ``suspend`` together are refused). ``name`` labels the
    command in tests and logs and defaults to ``fn.__qualname__``.
    """

    fn: Callable[[], object | None]
    write: bool = False
    suspend: bool = False
    name: str = ""

    def __post_init__(self) -> None:
        if self.write and self.suspend:
            raise ValueError("a command cannot be both write=True and suspend=True")
        if not self.name:
            label = getattr(self.fn, "__qualname__", None) or type(self.fn).__name__
            object.__setattr__(self, "name", label)

    @staticmethod
    def send(message: object) -> Cmd:
        """A command that delivers ``message`` in the same loop turn, with no thread."""
        return Cmd(_Send(message), name="send")


def is_inline(cmd: Cmd) -> bool:
    """Whether ``cmd`` came from :meth:`Cmd.send`, which the runtime delivers inline."""
    return isinstance(cmd.fn, _Send)


# --- messages -----------------------------------------------------------------


@experimental
@dataclass(frozen=True)
class KeyPress:
    """A key press, by name (see :data:`KEY_NAMES`; a character of text is its own name)."""

    name: str


@experimental
@dataclass(frozen=True)
class Paste:
    """Text pasted into the terminal, delivered as one message.

    Its line breaks are ``\\n`` and its tabs are kept, so a component decides what
    they mean (a one-line input joins the lines with a space); no other control
    character is delivered.
    """

    text: str


@experimental
@dataclass(frozen=True)
class Resize:
    """The terminal's new size in cells."""

    width: int
    height: int


@experimental
@dataclass(frozen=True)
class CmdError:
    """A command raised ``error``; the screen decides how to show it."""

    error: BaseException


@experimental
@dataclass(frozen=True)
class Quit[R]:
    """Ends the screen with ``result``, the value ``Terminal.run`` returns.

    The runtime consumes it; it never reaches ``update``. A screen sends it by
    returning ``Cmd.send(Quit(result))``.
    """

    result: R


@experimental
@dataclass(frozen=True)
class Cancel:
    """Ends the screen without a result (``interrupted`` for an interrupt, exit 130).

    Consumed by the runtime like :class:`Quit`.
    """

    interrupted: bool = False


@experimental
@dataclass(frozen=True)
class Back:
    """Esc after the focused component and the screen's bindings passed on it."""


@experimental
@dataclass(frozen=True)
class Interrupt:
    """Ctrl-c after the focused component and the screen's bindings passed on it."""


@experimental
@dataclass(frozen=True)
class NextField:
    """Tab after the focused component passed on it."""


@experimental
@dataclass(frozen=True)
class PrevField:
    """Shift-tab after the focused component passed on it."""


@experimental
@dataclass(frozen=True)
class Activate:
    """Enter after the focused component and the screen's bindings passed on it."""


@experimental
@dataclass(frozen=True)
class Help:
    """``?`` opened the help overlay (nothing before it wanted the key).

    Delivered to ``update`` for its news only: the overlay opens whatever
    ``update`` returns, so a screen can dismiss a message on any key.
    """


@experimental
@dataclass(frozen=True)
class Submit:
    """Ctrl-s after the focused component and the screen's bindings passed on it."""


# --- shared keys --------------------------------------------------------------


@dataclass(frozen=True)
class SharedKey:
    """One row of the shared-key table.

    ``message`` is delivered to ``update`` after the focused component and the
    screen's bindings passed on the key (``None``: the runtime owns the key);
    ``unhandled`` is what happens when ``update`` ignored that message too
    (``None``: nothing).
    """

    key: str
    label: str
    message: object | None
    unhandled: object | None = None


#: The keys every screen shares, in the order the footer and help overlay show them.
SHARED_KEYS: Mapping[str, SharedKey] = MappingProxyType(
    {
        shared.key: shared
        for shared in (
            SharedKey("esc", "back", Back(), Cancel()),
            SharedKey("ctrl-c", "quit", Interrupt(), Cancel(interrupted=True)),
            SharedKey("tab", "next field", NextField()),
            SharedKey("shift-tab", "previous field", PrevField()),
            SharedKey("enter", "activate", Activate()),
            SharedKey("ctrl-s", "submit", Submit()),
            SharedKey("?", "help", None),
        )
    }
)


#: The shared keys a narrow footer never drops: the ones that commit what the screen holds
#: (``ctrl-s``) or leave it (``esc``, ``ctrl-c``), and the way to every other key (``?``).
FOOTER_KEPT: frozenset[str] = frozenset({"ctrl-s", "ctrl-c", "esc", "?"})


# --- bindings, frame, screen -------------------------------------------------


@experimental
@dataclass(frozen=True)
class Binding:
    """A screen's own key: ``message`` goes to ``update`` when nothing else took the key.

    ``label`` is the footer text. ``message=None`` is a footer-only entry that
    documents a key a component handles. ``when`` limits the binding (and its
    footer entry) to models for which it returns true. ``key`` is a name from
    :data:`KEY_NAMES` or one character of text (the space bar is ``" "``) and
    never one of :data:`SHARED_KEYS`; :class:`Screen` refuses anything else.
    """

    key: str
    label: str
    message: object | None
    when: Callable[[Any], bool] | None = None


@experimental
@dataclass(frozen=True)
class Frame:
    """What a view draws with: the size it has and the theme's tokens.

    ``height`` is the rows left for the view (the footer is already taken off).
    Views and components take every glyph, style and box from here, never a
    literal, so a theme change reaches every screen.
    """

    width: int
    height: int
    theme: ThemeSpec

    def symbol(self, name: str) -> str:
        """The theme's glyph for ``name``, or the default theme's when it defines none."""
        if name not in SYMBOL_NAMES:
            raise ValueError(
                f"unknown symbol {name!r}; declared symbols: {', '.join(SYMBOL_NAMES)}"
            )
        if name in self.theme.symbols:
            return self.theme.symbols[name]
        return BUILTIN_THEMES["default"].symbols.get(name, "")

    def style(self, role: str) -> str:
        """The Rich style of the screen colour role ``role`` (empty when no theme styles it).

        Only the ``screen.*`` roles are served: a screen never reads the table roles.
        """
        if role not in SCREEN_ROLE_NAMES:
            raise ValueError(
                f"unknown screen color role {role!r}; screen roles: {', '.join(SCREEN_ROLE_NAMES)}"
            )
        if role in self.theme.color_roles:
            return self.theme.color_roles[role]
        return BUILTIN_THEMES["default"].color_roles.get(role, "")

    def box(self) -> Box | None:
        """The Rich box of the theme's border style; ``None`` when the border is ``none``."""
        from untaped.runtime.render import (  # noqa: PLC0415 - keeps Rich out of import time
            resolve_box,
        )

        return resolve_box(self.theme.border)

    def ellipsis(self) -> str:
        """The token that marks cut text."""
        return self.symbol("ellipsis")


@experimental
@dataclass(frozen=True)
class Screen[M, R]:
    """An interactive terminal UI: three pure functions and what the runtime needs to know.

    ``init`` returns the first model and its commands; ``update`` takes the
    model and a message and returns the next model and commands; ``view`` draws
    the model as a Rich renderable (a plain ``str`` is literal text). A screen
    ends by returning ``Cmd.send(Quit(result))`` or ``Cmd.send(Cancel())``.

    ``command`` and ``alternative`` are required: when there is no terminal the
    runtime fails with ``command`` needs a terminal; use ``alternative``.
    ``keys`` are the screen's own bindings; the shared keys (:data:`SHARED_KEYS`)
    belong to the SDK and cannot be rebound. ``shared_labels`` says what a shared
    key does *on this screen*, for the footer and the help overlay (``ctrl-s``
    "create" where the default says "submit"); it never changes what the key
    does. A value is a label, or a function of the model returning one (``None``
    for the default label, left out of the footer). The footer lists only the
    shared keys that have a label here, between the screen's bindings and
    ``esc back``; the overlay lists them all. ``? help`` is in the footer unless
    its label here is ``None``: say so where the focused place takes a ``?`` as
    text (a key goes to ``update`` first), so the footer never offers a help
    the key would not open. So label ``ctrl-s`` where it is
    the only way to keep what the screen holds: a footer too narrow for all its
    entries keeps that one, ``esc`` and ``? help`` and drops the others.
    ``layout`` is ``"full"`` (the whole terminal) or ``"inline"`` (below the
    cursor, erased when done).
    """

    init: Callable[[], tuple[M, Sequence[Cmd]]]
    update: Callable[[M, object], tuple[M, Sequence[Cmd]]]
    view: Callable[[M, Frame], RenderableType]
    title: str
    command: str
    alternative: str
    keys: tuple[Binding, ...] = ()
    shared_labels: Mapping[str, str | None | Callable[[M], str | None]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    layout: Literal["full", "inline"] = "full"

    def __post_init__(self) -> None:
        if not self.command.strip():
            raise ValueError("a screen needs a command: the one it shows when there is no terminal")
        if not self.alternative.strip():
            raise ValueError(
                "a screen needs an alternative: the non-interactive way to do what it does"
            )
        if self.layout not in ("full", "inline"):
            raise ValueError(f"layout must be 'full' or 'inline', not {self.layout!r}")
        for key in self.shared_labels:
            if key not in SHARED_KEYS:
                raise ValueError(
                    f"{key!r} cannot be relabelled; shared keys: {', '.join(SHARED_KEYS)}"
                )
        for binding in self.keys:
            if binding.key in SHARED_KEYS:
                raise ValueError(
                    f"key {binding.key!r} is shared by every screen and cannot be bound; "
                    f"shared keys: {', '.join(SHARED_KEYS)}"
                )
            if not is_key_name(binding.key):
                raise ValueError(
                    f"key {binding.key!r} is not a key name or a single character of text "
                    f"(a space is ' '); key names: {', '.join(KEY_NAMES)}"
                )


#: The fewest rows a cut help overlay needs to mark both sides and still show a key.
_MARKED_ROWS = 3
#: The cells the overlay's two columns spend on borders and padding.
_OVERLAY_EDGES = 7


@experimental
@dataclass(frozen=True)
class Footer:
    """The key hints under a screen and the help overlay, both built from bindings.

    ``bindings`` are the screen's active ones (the runtime filters on ``when``).
    ``labels`` are the screen's shared-key labels in force (see
    :attr:`Screen.shared_labels`): the footer lists the bindings, then the
    shared keys with a label, then ``esc back`` (or its label) and ``? help``
    (not with ``help=False``: the screen said ``?`` is text where the focus is);
    the overlay writes every shared key with its label, or the default one.
    A footer too narrow for its entries keeps the ones that commit or leave.
    While the runtime waits for a write after the screen quit, the footer reads
    ``saving`` and the ellipsis token instead. The separator and ellipsis are
    theme tokens, and keys appear as words, never arrow glyphs.
    """

    bindings: tuple[Binding, ...] = ()
    saving: bool = False
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    help: bool = True

    def _label(self, shared: SharedKey) -> str:
        return self.labels.get(shared.key, shared.label)

    def entries(self) -> tuple[tuple[str, str], ...]:
        """The ``(key, label)`` pairs the footer shows, in order."""
        relabelled = (
            (shared.key, self.labels[shared.key])
            for shared in SHARED_KEYS.values()
            if shared.key in self.labels and shared.key not in ("esc", "?")
        )
        return (
            *((key_label(binding.key), binding.label) for binding in self.bindings),
            *relabelled,
            ("esc", self._label(SHARED_KEYS["esc"])),
            *([("?", self._label(SHARED_KEYS["?"]))] if self.help else []),
        )

    def line(self, frame: Frame) -> Text:
        """The footer as one line of exactly ``frame.width`` cells.

        When the entries do not fit, they are dropped one by one from the last
        to the first (they stay in the help overlay), except the ones that
        commit or leave (:data:`FOOTER_KEPT`), which a screen cannot be used
        without. Once only those are left, the line is cut with the ellipsis.
        """
        from rich.text import Text  # noqa: PLC0415 - keeps Rich out of import time

        from untaped.screen.fit import fit_text  # noqa: PLC0415

        if self.saving:
            line = Text(f"saving{frame.ellipsis()}", style=frame.style("screen.accent"))
            return fit_text(line, frame.width, frame.ellipsis())
        entries = list(self.entries())
        while True:
            line = self._joined(frame, entries)
            droppable = [index for index, (key, _) in enumerate(entries) if key not in FOOTER_KEPT]
            if line.cell_len <= frame.width or not droppable:
                return fit_text(line, frame.width, frame.ellipsis())
            del entries[droppable[-1]]

    @staticmethod
    def _joined(frame: Frame, entries: Sequence[tuple[str, str]]) -> Text:
        from rich.text import Text  # noqa: PLC0415

        line = Text()
        separator = f" {frame.symbol('separator')} "
        for index, (key, label) in enumerate(entries):
            if index:
                line.append(separator, style=frame.style("screen.border"))
            line.append(key, style=frame.style("screen.accent"))
            line.append(f" {label}", style=frame.style("screen.muted"))
        return line

    def overlay(self, frame: Frame, offset: int = 0) -> RenderableType:
        """The help overlay: every active binding and every shared key, one per line.

        In a frame too short for them all it shows the keys from row ``offset``
        (:meth:`overlay_offset` moves it), and its first or last row names the
        key that scrolls to the keys hidden on that side and how many they are,
        so its title, border and caption always show.
        """
        from rich.cells import cell_len  # noqa: PLC0415
        from rich.table import Table  # noqa: PLC0415
        from rich.text import Text  # noqa: PLC0415

        from untaped.screen.fit import fit_text  # noqa: PLC0415

        keys = self._overlay_keys()
        room = self._overlay_room(frame)
        cut = len(keys) > room
        start = max(0, min(offset, len(keys) - room)) if cut else 0
        shown = keys[start : start + room] if cut else keys
        muted = frame.style("screen.muted")
        table = Table(
            show_header=False,
            box=frame.box(),
            border_style=frame.style("screen.border"),
            title="Keys",
            title_style=frame.style("screen.accent"),
            caption="esc closes help",
            caption_style=muted,
        )
        marked = cut and room >= _MARKED_ROWS
        above = start + 1 if marked and start > 0 else 0
        below = len(keys) - (start + room - 1) if marked and start + room < len(keys) else 0
        rows = [(Text(key), Text(label)) for key, label in shown]
        if above:
            rows[0] = (Text("up", muted), Text(f"{frame.ellipsis()} {above} more", muted))
        if below:
            rows[-1] = (Text("down", muted), Text(f"{frame.ellipsis()} {below} more", muted))
        key_width = None
        if cut:
            # A cut overlay counts its lines and keeps one width as it scrolls: each column is
            # as wide as its widest entry, and a label the frame has no room for is cut here.
            key_width = max(cell_len(key) for key, _ in keys)
            widest = max(cell_len(label) for _, label in keys)
            room_for_label = max(1, frame.width - key_width - _OVERLAY_EDGES)
            rows = [
                (key, fit_text(label, min(widest, room_for_label), frame.ellipsis()))
                for key, label in rows
            ]
        table.add_column(style=frame.style("screen.accent"), no_wrap=True, min_width=key_width)
        table.add_column(style=frame.style("screen.value"), no_wrap=cut)
        for key, label in rows:
            table.add_row(key, label)
        return table

    def overlay_offset(self, frame: Frame, offset: int, key: str) -> int:
        """The overlay's ``offset`` after ``key``, kept inside what ``frame`` leaves to scroll.

        Up and down move a row, pageup and pagedown a page, home and end go to
        either end; any other key leaves it where it is. An overlay that fits
        stays at ``0``.
        """
        room = self._overlay_room(frame)
        limit = max(0, len(self._overlay_keys()) - room)
        page = max(1, room - 2)
        steps = {
            "up": -1,
            "down": 1,
            "pageup": -page,
            "pagedown": page,
            "home": -limit,
            "end": limit,
        }
        return max(0, min(min(offset, limit) + steps.get(key, 0), limit))

    def _overlay_keys(self) -> list[tuple[str, str]]:
        return [
            *((key_label(binding.key), binding.label) for binding in self.bindings),
            *((shared.key, self._label(shared)) for shared in SHARED_KEYS.values()),
        ]

    def _overlay_room(self, frame: Frame) -> int:
        """The key rows the overlay can show: the frame less its title and caption and its box."""
        return max(1, frame.height - (4 if frame.box() is not None else 2))
