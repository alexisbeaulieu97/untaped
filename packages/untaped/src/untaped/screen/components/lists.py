"""The long lists: ``SearchList``, ``Tree``, ``Tags`` and ``ListEditor``.

``SearchList`` is a labelled box holding a search line, a window of rows and
a count line. Typing edits the query without a prefix key, the rows are the
items that match it best first (dimmed ones last, as
:func:`~untaped.screen.fuzzy.rank` orders them) with the matched letters in
bold and underline, and only the rows in the window are built, so a list of
thousands draws as fast as a short one. ``Tree`` is rows that expand into
their children, windowed the same way. ``Tags`` is the chosen items as
removable badges with a search list to add more, for a choice among too many
items to show. ``ListEditor`` is an ordered list of strings to add to, edit,
remove from and reorder; ``MapEditor`` sets or clears the value of each of a
fixed set of names.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import chain
from typing import Self

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.text import Text

from untaped.screen.components.box import field_box
from untaped.screen.components.choices import (
    ListItem,
    check_lead,
    clamped,
    item_row,
    mark_lead,
    moved_to,
    page_rows,
)
from untaped.screen.components.draw import (
    divider,
    inner_width,
    option_row,
    role_style,
    text_line,
    unboxed,
    window_lines,
)
from untaped.screen.components.layout import window
from untaped.screen.components.text import EditBuffer
from untaped.screen.core import Cmd, Frame, KeyPress, NextField, Paste, PrevField, is_text
from untaped.screen.fit import fit_text
from untaped.screen.fuzzy import Ranked, rank
from untaped.sdk.marks import experimental

__all__ = ["ListEditor", "MapEditor", "MapEntry", "SearchList", "Tags", "Tree", "TreeRow"]

#: The most list rows a ``SearchList`` shows at once, and the fewest it is squeezed to.
MAX_ROWS = 10
MIN_ROWS = 3
#: The frame rows a list leaves to all but its rows: a ``SearchList``'s two borders, search
#: line, rule, count line and help line, a ``Tree``'s borders and help line, and two more
#: for the screen around either.
_CHROME = 8
_TREE_CHROME = 5

type _Entry = Ranked[ListItem]


def default_rows(frame: Frame) -> int:
    """The rows a ``SearchList`` shows by default: up to :data:`MAX_ROWS`, fewer when short."""
    return max(MIN_ROWS, min(MAX_ROWS, frame.height - _CHROME))


#: The last few rankings, keyed by the query and the very ``items`` tuple (kept here, so an
#: identity check stays valid): a key press ranks once, not in ``update`` and again in ``view``.
_RANKINGS: list[tuple[str, tuple[ListItem, ...], list[_Entry]]] = []
_RANKINGS_KEPT = 8


def _ranked(query: str, items: tuple[ListItem, ...]) -> list[_Entry]:
    for cached_query, cached_items, ranked in _RANKINGS:
        if cached_query == query and cached_items is items:
            return ranked
    ranked = rank(query, items)
    _RANKINGS.insert(0, (query, items, ranked))
    del _RANKINGS[_RANKINGS_KEPT:]
    return ranked


@experimental
@dataclass(frozen=True)
class SearchList:
    """A search box over a list of :class:`ListItem` s, for lists too long to show whole.

    Typing, backspace, ``ctrl-u`` and ``ctrl-w`` edit the query; the rows are
    the items matching every word of it, best first, with the matched letters in
    bold and underline, and ``dimmed`` items last. Up, down, home and end move
    the cursor (the highlighted row), which goes back to the first row when the
    query changes. Enter, or space while the query is empty, toggles the row
    under the cursor in a ``multi`` list and picks it in a single one (enter on
    the item already picked is left to the form). Esc clears a query first and
    is left to the screen once it is empty. A space in a non-empty query is
    text, so a query of several words can be typed.

    ``selected`` holds the picked ids; ``value`` is them in item order (a tuple
    when ``multi``, the one id or ``""`` otherwise). ``note`` is shown after the
    counts. Only the window of rows around the cursor is built.

    ``caret`` and ``highlight`` choose which half of a focused list is drawn:
    the caret in the search line (typing) and the highlighted cursor row
    (browsing). Both are on by default; a screen whose focus is in one mode or
    the other turns the other off. ``caret_at`` is where the caret is drawn in
    the query, for a screen that edits the query itself (by default its end,
    where this list edits it). They change only the view.

    ``window_rows`` is the window's height (by default it follows the frame: up to
    :data:`MAX_ROWS`, less in a short one). ``entries`` are the matches already
    ranked, best first, for a screen that ranks the items itself and wants one
    ranking, not two; the list then ranks nothing and ``query`` is only shown
    and edited.
    """

    label: str
    items: tuple[ListItem, ...]
    query: str = ""
    cursor: int = 0
    selected: frozenset[str] = frozenset()
    multi: bool = False
    note: str = ""
    placeholder: str = "type to filter"
    help: str = ""
    error: str = ""
    caret: bool = True
    caret_at: int | None = None
    highlight: bool = True
    window_rows: int | None = None
    entries: tuple[_Entry, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cursor", clamped(self.cursor, len(self.matches)))

    @property
    def matches(self) -> Sequence[_Entry]:
        """The items matching the query, best first, each with its highlighted positions."""
        if self.entries is not None:
            return self.entries
        return _ranked(self.query, self.items)

    @property
    def value(self) -> tuple[str, ...] | str:
        """The picked ids in item order; for a single list, the one id (``""`` for none)."""
        picked = tuple(item.id for item in self.items if item.id in self.selected)
        if self.multi:
            return picked
        return picked[0] if picked else ""

    def with_error(self, text: str) -> Self:
        """This list showing ``text`` as its error (empty clears it)."""
        return replace(self, error=text)

    def validate(self) -> str:
        """Always fine: any pick, none included, is valid."""
        return ""

    def update(self, message: object) -> tuple[Self, list[Cmd]]:
        """Edit the query, move the cursor, or toggle or pick the row under it."""
        match message:
            case KeyPress(name):
                return self._key(name), []
            case Paste(text):
                return self._edited(EditBuffer(self.query, len(self.query)).paste(text)), []
        return self, []

    def _key(self, name: str) -> Self:
        matches = self.matches
        page = page_rows(self.window_rows, MAX_ROWS)
        step = moved_to(name, self.cursor, len(matches), page) if matches else None
        if step is not None:
            return replace(self, cursor=step) if step != self.cursor else self
        if name == "enter" or (name == " " and not self.query):
            return self._picked(matches)
        if name == "esc":
            return replace(self, query="", cursor=0) if self.query else self
        if name in ("backspace", "ctrl-u", "ctrl-w") or is_text(name):
            return self._edited(EditBuffer(self.query, len(self.query)).key(name))
        return self

    def _edited(self, edited: EditBuffer | None) -> Self:
        if edited is None or edited.text == self.query:
            return self
        return replace(self, query=edited.text, cursor=0, error="")

    def _picked(self, matches: Sequence[_Entry]) -> Self:
        if not matches:
            return self
        item_id = matches[self.cursor].item.id
        if self.multi:
            return replace(self, selected=self.selected ^ {item_id}, error="")
        if self.selected == {item_id}:
            return self
        return replace(self, selected=frozenset({item_id}), error="")

    def view(
        self, frame: Frame, *, focused: bool = False, width: int | None = None
    ) -> RenderableType:
        """The box: the search line, a window of rows around the cursor and the count line."""
        inner = inner_width(frame, width)
        matches = self.matches
        size = self.window_rows or default_rows(frame)
        first, shown = window(matches, self.cursor, size)
        body: list[RenderableType] = [
            text_line(
                frame,
                inner,
                self.query,
                len(self.query) if self.caret_at is None else self.caret_at,
                focused=focused and self.caret,
                placeholder=self.placeholder,
            )
        ]
        if (rule := divider(frame, inner)) is not None:
            body.append(rule)
        rows = [
            self._row(
                frame, inner, entry, focused and self.highlight and first + offset == self.cursor
            )
            for offset, entry in enumerate(shown)
        ]
        if not matches:
            rows.append(Text("no matches", style=role_style(frame, "screen.muted")))
        # Hold the height steady while the query narrows the list, so nothing below it jumps.
        rows.extend(Text("") for _ in range(min(size, len(self.items)) - len(rows)))
        body.extend(rows)
        body.append(self._counts(frame, inner, len(matches)))
        return field_box(
            frame,
            self.label,
            Group(*body),
            focused=focused,
            error=self.error,
            help=self.help,
            width=width,
        )

    def _row(self, frame: Frame, inner: int, entry: _Entry, cursor: bool) -> Text:
        item = entry.item
        on = item.id in self.selected
        lead = (
            check_lead(frame, on=on, cursor=cursor)
            if self.multi
            else mark_lead(frame, item, cursor=cursor, chosen=on, show=True)
        )
        return item_row(
            frame, inner, item, cursor=cursor, chosen=on, lead=lead, marks=entry.positions
        )

    def _counts(self, frame: Frame, inner: int, matching: int) -> Text:
        """The muted count line, right-aligned: matches, picks (multi) and the note."""
        parts = [f"{matching} of {len(self.items)}" if self.query else str(len(self.items))]
        if self.multi and self.selected:
            parts.append(f"{len(self.selected)} selected")
        if self.note:
            parts.append(self.note)
        counts = f" {frame.symbol('separator')} ".join(parts)
        line = Text(" " * max(0, inner - cell_len(counts)) + counts)
        line.stylize(role_style(frame, "screen.muted"))
        return fit_text(line, inner, frame.ellipsis())


@experimental
@dataclass(frozen=True)
class TreeRow:
    """One row of a :class:`Tree`: ``id`` is unique in the tree, ``summary`` is shown right-aligned.

    A row with ``children`` can be expanded; one without is a leaf. In a row too
    narrow for both, the summary is cut and then left out before the label is.
    """

    id: str
    label: str
    summary: str = ""
    children: tuple[TreeRow, ...] = ()


@dataclass(frozen=True)
class _Shown:
    """A row on screen: how deep it sits and where its parent row is in the shown list."""

    row: TreeRow
    depth: int
    parent: int | None


def _shown(rows: tuple[TreeRow, ...], expanded: frozenset[str]) -> list[_Shown]:
    """The rows that are visible: every top row and the children of each expanded row, in order."""
    shown: list[_Shown] = []

    def walk(level: tuple[TreeRow, ...], depth: int, parent: int | None) -> None:
        for row in level:
            index = len(shown)
            shown.append(_Shown(row, depth, parent))
            if row.children and row.id in expanded:
                walk(row.children, depth + 1, index)

    walk(rows, 0, None)
    return shown


@experimental
@dataclass(frozen=True)
class Tree:
    """Rows that expand into their children, in a labelled box; only a window of them is built.

    ``expanded`` holds the ids of the open rows and ``cursor`` indexes the
    visible rows. Up, down, home and end move; right opens a closed row (and
    steps into an open one), left closes an open row (and steps out to the
    parent of a closed one), enter toggles a row that has children. A key a row
    cannot use, such as right on a leaf, is left to the parent, so a screen can
    give left and right another meaning there. ``value`` is the id of the row
    under the cursor (``""`` for an empty tree). ``window_rows`` is the number
    of rows shown at once (by default it follows the frame, as a
    :class:`SearchList`'s does).
    """

    label: str
    rows: tuple[TreeRow, ...]
    expanded: frozenset[str] = frozenset()
    cursor: int = 0
    help: str = ""
    error: str = ""
    window_rows: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cursor", clamped(self.cursor, len(self._on_screen)))

    @cached_property
    def _on_screen(self) -> list[_Shown]:
        """The visible rows, walked once per tree (``update`` makes a new tree for any change)."""
        return _shown(self.rows, self.expanded)

    @property
    def value(self) -> str:
        """The id of the row under the cursor (empty when the tree is empty)."""
        visible = self._on_screen
        return visible[self.cursor].row.id if visible else ""

    def with_error(self, text: str) -> Self:
        """This tree showing ``text`` as its error (empty clears it)."""
        return replace(self, error=text)

    def validate(self) -> str:
        """Always fine: a tree holds no input."""
        return ""

    def update(self, message: object) -> tuple[Self, list[Cmd]]:
        """Move the cursor, expand or collapse the row under it, or step to its parent."""
        if not isinstance(message, KeyPress):
            return self, []
        visible = self._on_screen
        if not visible:
            return self, []
        page = page_rows(self.window_rows, MAX_ROWS)
        step = moved_to(message.name, self.cursor, len(visible), page)
        if step is not None:
            return (replace(self, cursor=step) if step != self.cursor else self), []
        current = visible[self.cursor]
        row, opened = current.row, current.row.id in self.expanded
        match message.name:
            case "right" if row.children:
                if opened:
                    return replace(self, cursor=self.cursor + 1), []
                return replace(self, expanded=self.expanded | {row.id}), []
            case "left" if row.children and opened:
                return replace(self, expanded=self.expanded - {row.id}), []
            case "left" if current.parent is not None:
                return replace(self, cursor=current.parent), []
            case "enter" if row.children:
                return replace(self, expanded=self.expanded ^ {row.id}), []
        return self, []

    def view(
        self, frame: Frame, *, focused: bool = False, width: int | None = None
    ) -> RenderableType:
        """The box: one line per visible row, indented by depth, in a window around the cursor."""
        inner = inner_width(frame, width)
        size = self.window_rows or max(MIN_ROWS, min(MAX_ROWS, frame.height - _TREE_CHROME))
        visible = self._on_screen
        rows = window_lines(
            frame,
            inner,
            len(visible),
            self.cursor,
            size,
            lambda index: self._row(frame, inner, visible[index], focused and index == self.cursor),
        )
        if not rows:
            rows.append(Text(""))
        return field_box(
            frame,
            self.label,
            Group(*rows),
            focused=focused,
            error=self.error,
            help=self.help,
            width=width,
        )

    def _row(self, frame: Frame, inner: int, entry: _Shown, cursor: bool) -> Text:
        row = entry.row
        layers = ("screen.highlight",) if cursor else ()
        edge = role_style(frame, *layers, "screen.muted")
        opened = row.id in self.expanded
        if row.children:
            marker = frame.symbol("tree.open" if opened else "tree.closed")
        else:
            marker = " " * cell_len(frame.symbol("tree.open"))
        label_style = role_style(frame, "screen.highlight" if cursor else "screen.value")
        return option_row(
            frame,
            inner,
            lead=[(" " * (2 * entry.depth), edge), (marker, edge), (" ", edge)],
            label=row.label,
            label_style=label_style,
            trail=row.summary,
            trail_style=label_style if cursor else role_style(frame, "screen.muted"),
            base=role_style(frame, "screen.highlight") if cursor else None,
            label_first=True,
        )


#: The most lines of badges a ``Tags`` shows; more are cut with the ellipsis.
MAX_BADGE_LINES = 3


@experimental
@dataclass(frozen=True)
class Tags:
    """The chosen items as removable badges in a labelled box, with a search list to add more.

    ``selected`` holds the chosen ids in the order they were added; ``value`` is
    that tuple. Backspace or delete removes the last badge; enter opens the menu
    (a single :class:`SearchList` of the items not chosen yet) while the field
    is focused, where a pick adds the badge and closes the menu, and esc clears
    its query and then closes it. Esc, enter and the editing keys are left to the
    screen whenever the field has no use for them (a closed menu and no badge
    for esc; no item left to add for enter). While the menu is open enter is
    always its own, even with no row to pick, and tab or shift-tab close it and
    then move focus on.
    """

    label: str
    items: tuple[ListItem, ...]
    selected: tuple[str, ...] = ()
    menu_open: bool = False
    menu: SearchList | None = field(default=None, repr=False)
    help: str = ""
    error: str = ""

    def __post_init__(self) -> None:
        if not self.menu_open:
            object.__setattr__(self, "menu", None)
        elif self.menu is None:
            object.__setattr__(self, "menu", self._fresh_menu())

    @property
    def value(self) -> tuple[str, ...]:
        """The chosen ids, in the order they were added."""
        return self.selected

    def _available(self) -> tuple[ListItem, ...]:
        return tuple(item for item in self.items if item.id not in self.selected)

    def _fresh_menu(self) -> SearchList:
        return SearchList("", self._available())

    def with_error(self, text: str) -> Self:
        """This field showing ``text`` as its error (empty clears it)."""
        return replace(self, error=text)

    def validate(self) -> str:
        """Always fine: any choice, none included, is valid."""
        return ""

    def update(self, message: object) -> tuple[Self, list[Cmd]]:
        """Open the menu, remove the last badge, or (with the menu open) drive the menu."""
        if self.menu is not None:
            return self._in_menu(self.menu, message)
        if not isinstance(message, KeyPress):
            return self, []
        if message.name == "enter" and self._available():
            return replace(self, menu_open=True, menu=self._fresh_menu()), []
        if message.name in ("backspace", "delete") and self.selected:
            return replace(self, selected=self.selected[:-1], error=""), []
        return self, []

    def _in_menu(self, menu: SearchList, message: object) -> tuple[Self, list[Cmd]]:
        if isinstance(message, NextField | PrevField):
            # Close the menu, then hand the move on so the form moves focus off a closed field.
            return replace(self, menu_open=False, menu=None), [Cmd.send(message)]
        updated, _ = menu.update(message)
        if updated is not menu:
            if picked := updated.value:
                return (
                    replace(
                        self,
                        selected=(*self.selected, str(picked)),
                        menu_open=False,
                        menu=None,
                        error="",
                    ),
                    [],
                )
            return replace(self, menu=updated), []
        if isinstance(message, KeyPress):
            if message.name == "esc":
                return replace(self, menu_open=False, menu=None), []
            if message.name == "enter":
                # An open menu keeps enter even with no row to pick, so a form never submits.
                return replace(self, menu=menu), []
        return self, []

    def view(
        self, frame: Frame, *, focused: bool = False, width: int | None = None
    ) -> RenderableType:
        """The box: badges and the add hint, and while open and focused the menu under a rule."""
        inner = inner_width(frame, width)
        body: list[RenderableType] = [*self._badges(frame, inner, focused)]
        if self.menu is not None and focused:
            if (rule := divider(frame, inner)) is not None:
                body.append(rule)
            body.append(self.menu.view(unboxed(frame), focused=True, width=inner))
        return field_box(
            frame,
            self.label,
            Group(*body),
            focused=focused,
            error=self.error,
            help=self.help,
            width=width,
        )

    def _badges(self, frame: Frame, inner: int, focused: bool) -> list[Text]:
        """The badges, then the add hint, wrapped to ``inner`` cells and cut after a few lines."""
        chosen = set(self.selected)
        labels = {item.id: item.label for item in self.items if item.id in chosen}
        cells = (
            Text.assemble(
                (
                    labels.get(item_id, item_id),
                    role_style(frame, "screen.value", "screen.emphasis"),
                ),
                " ",
                (frame.symbol("tag.remove"), role_style(frame, "screen.muted")),
            )
            for item_id in self.selected
        )
        hint = role_style(frame, "screen.accent" if focused else "screen.muted")
        add = Text(f"{frame.symbol('tag.add')} add", style=hint)
        lines = [Text()]
        for cell in chain(cells, [add]):
            if len(lines) > MAX_BADGE_LINES:
                break  # the rest would be cut anyway, so build no more badges
            cell = fit_text(cell, min(cell.cell_len, inner), frame.ellipsis())
            if lines[-1].cell_len and lines[-1].cell_len + 2 + cell.cell_len > inner:
                lines.append(Text())
            if lines[-1].cell_len:
                lines[-1].append("  ")
            lines[-1].append_text(cell)
        if len(lines) > MAX_BADGE_LINES:
            lines = lines[:MAX_BADGE_LINES]
            lines[-1].append(f" {frame.ellipsis()}", style=role_style(frame, "screen.muted"))
            lines[-1] = fit_text(lines[-1], inner, frame.ellipsis())
        return lines


@dataclass(frozen=True)
class ListEditor:
    """An ordered list of strings in a labelled box: add, edit, remove and move its items.

    The rows are the items, then ``+ add``, then ``done``. Enter on an item
    edits it in place and enter again keeps the edit (an emptied item is
    removed), esc drops it; enter on ``+ add`` opens an empty item at the end.
    ``delete`` or ``backspace`` removes the item under the cursor; ``m`` picks
    it up, up and down carry it, and enter or esc puts it down. Enter on
    ``done`` is left to the screen, which commits the list as ctrl-s does.
    ``value`` is the items, in order, with an open item as enter would keep it,
    so ctrl-s keeps it too. Lines pasted into a new item become one item each.
    ``validator`` checks one item when it is kept; its error shows and the item
    stays open.
    """

    label: str
    items: tuple[str, ...] = ()
    cursor: int = 0
    editing: EditBuffer | None = None
    """The open item's text; at ``len(items)`` it is a new one."""
    moving: bool = False
    help: str = ""
    error: str = ""
    validator: Callable[[str], str] | None = None
    window_rows: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cursor", max(0, min(self.cursor, len(self.items) + 1)))

    @property
    def rows(self) -> int:
        """The rows it shows when nothing is windowed: the items, ``+ add`` and ``done``."""
        return len(self.items) + 2

    @property
    def value(self) -> tuple[str, ...]:
        """The items, in order, an open item as enter would keep it (so ctrl-s keeps it too)."""
        return self.items if self.editing is None else self._kept(self.editing.text).items

    def with_error(self, text: str) -> Self:
        """This list showing ``text`` as its error (empty clears it)."""
        return replace(self, error=text)

    def validate(self) -> str:
        """The open item's own error (empty when it is fine); each kept item passed its check."""
        if self.editing is None or self.validator is None or not self.editing.text.strip():
            return ""
        return self.validator(self.editing.text)

    def update(self, message: object) -> tuple[Self, list[Cmd]]:
        """Edit the open item, carry the picked-up one, or act on the row under the cursor."""
        if self.editing is not None:
            return self._edit(self.editing, message), []
        if not isinstance(message, KeyPress):
            return self, []
        if self.moving:
            return self._move(message.name), []
        return self._act(message.name), []

    def _edit(self, buffer: EditBuffer, message: object) -> Self:
        match message:
            case KeyPress("enter"):
                return self._kept(buffer.text)
            case KeyPress("esc"):
                return replace(self, editing=None, error="")
            case KeyPress(name):
                edited = buffer.key(name)
            case Paste(text) if self.cursor == len(self.items) and "\n" in text.strip():
                before, after = buffer.text[: buffer.cursor], buffer.text[buffer.cursor :]
                return self._pasted(before + text + after)
            case Paste(text):
                edited = buffer.paste(text)
            case _:
                return self
        if edited is None:
            return self
        return replace(self, editing=edited, error="")

    def _pasted(self, text: str) -> Self:
        """Lines pasted into a new item (with what was typed there): one item each, blanks left out.

        A refused line keeps them all out, and its error names it.
        """
        lines = tuple(line for line in text.splitlines() if line.strip())
        check = self.validator or (lambda _: "")
        refused = next(((line, error) for line in lines if (error := check(line))), None)
        if refused is not None:
            return replace(self, error=f"{refused[0]!r}: {refused[1]}")
        items = (*self.items, *lines)
        return replace(self, items=items, cursor=len(items), editing=None, error="")

    def _kept(self, text: str) -> Self:
        at = self.cursor
        if not text.strip():
            items = self.items[:at] + self.items[at + 1 :]
            return replace(self, items=items, editing=None, error="")
        error = self.validator(text) if self.validator is not None else ""
        if error:
            return replace(self, error=error)
        items = (*self.items[:at], text, *self.items[at + 1 :])
        cursor = at + 1 if at == len(self.items) else at
        return replace(self, items=items, cursor=cursor, editing=None, error="")

    def _move(self, name: str) -> Self:
        at = self.cursor
        if name in ("enter", "esc", "m"):
            return replace(self, moving=False)
        step = {"up": -1, "down": 1}.get(name)
        if step is None or not 0 <= at + step < len(self.items):
            return self
        items = list(self.items)
        items[at], items[at + step] = items[at + step], items[at]
        return replace(self, items=tuple(items), cursor=at + step)

    def _act(self, name: str) -> Self:
        at, count = self.cursor, len(self.items)
        moved = moved_to(name, at, count + 2, page_rows(self.window_rows, MAX_ROWS))
        if moved is not None:
            return replace(self, cursor=moved) if moved != at else self
        if name == "enter" and at <= count:
            text = self.items[at] if at < count else ""
            return replace(self, editing=EditBuffer(text, len(text)), error="")
        if at < count and name in ("delete", "backspace"):
            return replace(self, items=self.items[:at] + self.items[at + 1 :], error="")
        if at < count and name == "m" and count > 1:
            return replace(self, moving=True)
        return self

    def view(
        self, frame: Frame, *, focused: bool = False, width: int | None = None
    ) -> RenderableType:
        """The box: one row per item, ``+ add`` and ``done``, a window around the cursor."""
        inner = inner_width(frame, width)
        labels = (*self.items, "+ add", "done")
        size = self.window_rows or max(MIN_ROWS, min(MAX_ROWS, frame.height - _CHROME))
        rows = window_lines(
            frame,
            inner,
            len(labels),
            self.cursor,
            size,
            lambda index: self._row(frame, inner, index, labels[index], focused=focused),
        )
        return field_box(
            frame, self.label, Group(*rows), focused=focused, error=self.error, help=self.help,
            width=width,
        )  # fmt: skip

    def _row(self, frame: Frame, inner: int, index: int, label: str, *, focused: bool) -> Text:
        here = focused and index == self.cursor
        if here and self.editing is not None:
            return text_line(frame, inner, self.editing.text, self.editing.cursor, focused=True)
        item = index < len(self.items)
        style = role_style(frame, "screen.value" if item else "screen.muted")
        return option_row(
            frame,
            inner,
            label=label,
            label_style=role_style(frame, "screen.highlight") if here else style,
            trail="moving" if here and self.moving else "",
            trail_style=role_style(frame, "screen.highlight"),
            base=role_style(frame, "screen.highlight") if here else None,
        )


@dataclass(frozen=True)
class MapEntry:
    """One name a :class:`MapEditor` shows: its value while the map doesn't set it, and why."""

    name: str
    value: str | None
    """``None`` when nothing sets the name: it shows ``unset``."""
    source: str
    known: bool = True
    """``False`` for a name the map sets but doesn't accept; it shows ``unknown``."""
    wins: str = ""
    """What sets the name over the map (a variable): shown beside a value the map sets."""


@dataclass(frozen=True)
class MapEditor:
    """A fixed set of names, each with its value, in a labelled box: set or clear each one.

    The rows are the names, then ``done``. ``own`` is what this map sets
    itself (the rest is inherited); ``value`` is ``own`` after the edits, an
    open value as enter would keep it. Enter on a name edits its value in
    place, enter again keeps it (an empty value too; an inherited value kept
    unchanged stays inherited, while an unset one kept empty is set blank),
    esc drops the edit. ``delete`` or
    ``backspace`` clears a name the map sets, so it shows what it inherits
    again. Enter on ``done`` is left to the screen,
    which writes the map as ctrl-s does. A name set here shows ``own_source``.
    """

    label: str
    entries: tuple[MapEntry, ...]
    own: tuple[tuple[str, str], ...] = ()
    own_source: str = ""
    cursor: int = 0
    editing: EditBuffer | None = None
    help: str = ""
    error: str = ""
    window_rows: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cursor", max(0, min(self.cursor, len(self.entries))))

    @property
    def rows(self) -> int:
        """The rows it shows when nothing is windowed: the names and ``done``."""
        return len(self.entries) + 1

    @property
    def value(self) -> dict[str, str]:
        """What this map sets, an open value as enter would keep it."""
        return dict((self if self.editing is None else self._kept(self.editing.text)).own)

    def with_error(self, text: str) -> Self:
        """This map showing ``text`` as its error (empty clears it)."""
        return replace(self, error=text)

    def validate(self) -> str:
        """Always fine: each value is the model's to check when the map is written."""
        return ""

    def update(self, message: object) -> tuple[Self, list[Cmd]]:
        """Edit the open value, or act on the name under the cursor."""
        if self.editing is not None:
            return self._edit(self.editing, message), []
        if not isinstance(message, KeyPress):
            return self, []
        at, count = self.cursor, len(self.entries)
        moved = moved_to(message.name, at, count + 1, page_rows(self.window_rows, MAX_ROWS))
        if moved is not None:
            return (replace(self, cursor=moved) if moved != at else self), []
        if at == count:
            return self, []
        name = self.entries[at].name
        if message.name == "enter":
            text = dict(self.own).get(name, self.entries[at].value or "")
            return replace(self, editing=EditBuffer(text, len(text)), error=""), []
        if message.name in ("delete", "backspace") and name in dict(self.own):
            return self._set(name, None), []
        return self, []

    def _edit(self, buffer: EditBuffer, message: object) -> Self:
        match message:
            case KeyPress("enter"):
                return self._kept(buffer.text)
            case KeyPress("esc"):
                return replace(self, editing=None)
            case KeyPress(name):
                edited = buffer.key(name)
            case Paste(text):
                edited = buffer.paste(text)
            case _:
                return self
        return self if edited is None else replace(self, editing=edited, error="")

    def _kept(self, text: str) -> Self:
        entry = self.entries[self.cursor]
        if entry.name not in dict(self.own) and entry.value is not None and text == entry.value:
            return replace(self, editing=None)  # the inherited value, kept as it was: not copied
        return self._set(entry.name, text)

    def _set(self, name: str, value: str | None) -> Self:
        own = {key: text for key, text in self.own if key != name}
        if value is not None:
            own[name] = value
        ordered = tuple(
            (entry.name, own[entry.name]) for entry in self.entries if entry.name in own
        )
        return replace(self, own=ordered, editing=None, error="")

    def view(
        self, frame: Frame, *, focused: bool = False, width: int | None = None
    ) -> RenderableType:
        """The box: one row per name (name, value, source), then ``done``."""
        inner = inner_width(frame, width)
        size = self.window_rows or max(MIN_ROWS, min(MAX_ROWS, frame.height - _CHROME))
        name_width = min(max((cell_len(e.name) for e in self.entries), default=0), inner // 2)
        rows = window_lines(
            frame,
            inner,
            len(self.entries) + 1,
            self.cursor,
            size,
            lambda index: self._row(frame, inner, index, name_width, focused=focused),
        )
        return field_box(
            frame, self.label, Group(*rows), focused=focused, error=self.error, help=self.help,
            width=width,
        )  # fmt: skip

    def _row(self, frame: Frame, inner: int, index: int, name_width: int, *, focused: bool) -> Text:
        here = focused and index == self.cursor
        highlight = role_style(frame, "screen.highlight")
        if index == len(self.entries):
            style = highlight if here else role_style(frame, "screen.muted")
            return option_row(
                frame, inner, label="done", label_style=style, base=highlight if here else None
            )
        entry = self.entries[index]
        own = dict(self.own)
        name = fit_text(Text(entry.name), name_width, frame.ellipsis()).plain.ljust(name_width)
        if here and self.editing is not None:
            line = Text(f"{name}  ", style=role_style(frame, "screen.value"))
            buffer = self.editing
            line.append_text(
                text_line(
                    frame, max(inner - name_width - 2, 1), buffer.text, buffer.cursor, focused=True
                )
            )
            return line
        value = own.get(entry.name, entry.value)
        value = "unset" if value is None else value or "(blank)"
        source = entry.source
        if entry.name in own:
            source = f"{self.own_source}, {entry.wins} wins" if entry.wins else self.own_source
        trail = source if entry.known else f"unknown  {source}"
        style = highlight if here else role_style(frame, "screen.value")
        return option_row(
            frame,
            inner,
            label=f"{name}  {value}",
            label_style=style,
            trail=trail,
            trail_style=highlight if here else role_style(frame, "screen.muted"),
            base=highlight if here else None,
        )
