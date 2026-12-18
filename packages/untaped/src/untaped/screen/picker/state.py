"""Pure state machine behind the picker: one key name in, a new frozen state out.

Nothing here touches a terminal, so every interaction is unit-testable. The
picker screen (:mod:`untaped.screen.picker.screen`) hands each key name such as ``up``,
``enter`` or ``ctrl-s`` (or one printable character) to :func:`handle`, and
draws the state with the screen components.

The name, the search and a setting being edited are text fields: each is
edited through the kit's :class:`~untaped.screen.components.text.EditBuffer`,
at the one caret the state holds for the field the keyboard is in.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal

from untaped.screen.components.text import EditBuffer
from untaped.screen.fuzzy import Ranked, rank
from untaped.screen.picker import (
    PickCatalog,
    Picked,
    PickItem,
    PickRequest,
    PickResult,
    PickSetting,
)

Focus = Literal["title", "search", "list", "selected"]
Outcome = Literal["running", "confirmed", "cancelled", "interrupted"]
"""How the picker ended: esc cancels, ctrl-c is an interrupt (exit 130 at the command)."""

ALL = "\x00all"
"""Row owner for the all-items defaults row."""
CREATE = "\x00create"
"""Row owner for the [ Create ] button."""

Row = tuple[str, str | None]
"""``(owner, setting key)``; a ``None`` key is the owner's header row."""


@dataclass(frozen=True)
class PickerState:
    """Everything on screen; replaced, never mutated."""

    request: PickRequest
    items: tuple[PickItem, ...]
    note: str
    title: str
    focus: Focus
    defaults: Mapping[str, str]
    known: Mapping[str, PickItem]
    query: str = ""
    cursor: int = 0
    selected: tuple[str, ...] = ()
    overrides: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    row: Row = (ALL, None)
    editing: str | None = None
    caret: int | None = None
    """Where the caret is in the field being typed in (the name, the search or the setting
    being edited). ``None`` is its end, where it starts each time the keyboard moves to a field."""
    choice: int = 0
    """Which candidate of the setting being edited is highlighted (see :func:`completions`)."""
    quitting: bool = False
    interrupting: bool = False
    """Ctrl-c opened the discard question, so a yes to it ends as the interrupt it was."""
    refreshing: bool = False
    stale: bool = False
    error: str = ""
    outcome: Outcome = "running"


def initial_state(request: PickRequest) -> PickerState:
    """The state the picker opens in."""
    needs_title = bool(request.title_label) and not request.title
    return PickerState(
        request=request,
        items=request.catalog.items,
        note=request.catalog.note,
        title=request.title,
        focus="title" if needs_title else "search",
        defaults={setting.key: setting.default for setting in request.settings},
        known={item.id: item for item in request.catalog.items},
    )


# --- derived views ---------------------------------------------------------


_VisibleKey = tuple[str, tuple[PickItem, ...], Callable[[str], PickItem | None] | None]
_last_visible: list[tuple[_VisibleKey, tuple[PickItem, ...], list[Ranked[PickItem]]]] = []
"""One-slot cache; the key holds ``items`` itself, so identity checks stay valid."""


def visible(state: PickerState) -> list[Ranked[PickItem]]:
    """The left-pane rows for the current query, best match first (memoised)."""
    return _memoised(state)[1]


def candidates(state: PickerState) -> tuple[PickItem, ...]:
    """The items the query is matched against: the catalog, with the ad-hoc item first (memoised).

    The same tuple object comes back while the query and the catalog stay put, so
    a view can key what it builds from the items on it.
    """
    return _memoised(state)[0]


def _memoised(state: PickerState) -> tuple[tuple[PickItem, ...], list[Ranked[PickItem]]]:
    if _last_visible:
        (query, items, adhoc), pool, ranked = _last_visible[0]
        if query == state.query and items is state.items and adhoc is state.request.adhoc:
            return pool, ranked
    pool = _candidates(state)
    ranked = rank(state.query, pool)
    key = (state.query, state.items, state.request.adhoc)
    _last_visible[:] = [(key, pool, ranked)]
    return pool, ranked


def _candidates(state: PickerState) -> tuple[PickItem, ...]:
    items = state.items
    query = state.query.strip()
    if state.request.adhoc is not None and query:
        extra = state.request.adhoc(query)
        if extra is not None and all(item.id != extra.id for item in items):
            items = (extra, *items)
    return items


def rows(state: PickerState) -> list[Row]:
    """The right-pane rows; only the highlighted owner shows its setting rows."""
    expanded = state.row[0]
    out: list[Row] = []
    for owner in (ALL, *state.selected):
        out.append((owner, None))
        if owner == expanded:
            out.extend((owner, setting.key) for setting in state.request.settings)
    out.append((CREATE, None))
    return out


def row_index(state: PickerState) -> int:
    """Where the highlighted row sits in :func:`rows` (0 if it is gone)."""
    all_rows = rows(state)
    return all_rows.index(state.row) if state.row in all_rows else 0


def setting_for(state: PickerState, key: str) -> PickSetting:
    """The request's setting with this key."""
    return next(setting for setting in state.request.settings if setting.key == key)


def setting_value(state: PickerState, owner: str, key: str) -> str:
    """The effective value: the owner's override, else the default."""
    own = state.overrides.get(owner, {})
    return own[key] if owner != ALL and key in own else state.defaults[key]


def is_inherited(state: PickerState, owner: str, key: str) -> bool:
    """Whether an item row shows the default rather than its own value."""
    return owner != ALL and key not in state.overrides.get(owner, {})


def completions(state: PickerState) -> list[str]:
    """Candidates for the text field being edited: those that start with the buffer and add to it.

    Up and down move ``state.choice`` among them and tab takes that one.
    """
    owner, key = state.row
    if state.editing is None or key is None:
        return []
    setting = setting_for(state, key)
    if setting.complete is None:
        return []
    item_id = None if owner == ALL else owner
    typed = state.editing
    return [v for v in setting.complete(item_id) if v.startswith(typed) and v != typed]


def caret_in(state: PickerState, text: str) -> int:
    """Where the caret is in ``text``, the field being typed in."""
    return _buffer(text, state.caret).cursor


def result(state: PickerState) -> PickResult:
    """The confirmed selection with every setting resolved."""
    keys = [setting.key for setting in state.request.settings]
    picks = tuple(
        Picked(
            item=state.known[item_id],
            settings={key: setting_value(state, item_id, key) for key in keys},
        )
        for item_id in state.selected
    )
    return PickResult(title=state.title.strip(), defaults=dict(state.defaults), picks=picks)


# --- catalog refresh -------------------------------------------------------


def begin_refresh(state: PickerState) -> PickerState:
    """Mark a background refresh as running."""
    return replace(state, refreshing=True)


def with_catalog(state: PickerState, catalog: PickCatalog) -> PickerState:
    """Swap in a refreshed catalog; selected items stay selected."""
    known = {**state.known, **{item.id: item for item in catalog.items}}
    swapped = replace(
        state, items=catalog.items, note=catalog.note, known=known, refreshing=False, stale=False
    )
    return replace(swapped, cursor=min(state.cursor, max(0, len(visible(swapped)) - 1)))


def refresh_failed(state: PickerState, message: str) -> PickerState:
    """Keep the current catalog, say why the refresh failed, and mark it stale."""
    return replace(state, refreshing=False, stale=True, error=f"refresh failed: {message}")


# --- key handling ----------------------------------------------------------


def handle(state: PickerState, key: str) -> PickerState:
    """Apply one key: a key name or one printable character; ignored once decided."""
    return press(state, key)[0]


def press(state: PickerState, key: str) -> tuple[PickerState, bool]:
    """Apply one key, and say whether the picker had a use for it.

    Whatever the key, the error on screen is dismissed in the state returned.
    Unused keys are those the focus does not bind and does not type (a letter
    or ``home`` while the settings are focused, ``?`` in the list, esc with no
    query to clear), so a screen can leave them to the keys it shares with
    every other screen.
    """
    if state.outcome != "running":
        return state, False
    if state.error:
        state = replace(state, error="")
    new, used = _pressed(state, key)
    return _settled(state, new), used


def _pressed(state: PickerState, key: str) -> tuple[PickerState, bool]:
    if state.quitting:
        return _answer_quit(state, key), True
    if state.editing is not None:
        return _edit_key(state, key), True
    if key == "esc" and state.focus in ("search", "list"):
        return (_clear_query(state), True) if state.query else (state, False)
    action = _GLOBAL.get(key) or _BY_FOCUS[state.focus].get(key)
    if action is not None:
        return action(state), True
    if state.focus in ("title", "search"):
        # A text field has the keyboard: every key the kit's buffer edits with is its own.
        edited = _edited(state, lambda buffer: buffer.key(key))
        return (state, False) if edited is None else (edited, True)
    if state.focus == "list" and len(key) == 1 and key.isprintable() and key != "?":
        # A character typed in the list goes on searching; ``?`` is the help key there.
        return _type(state, key), True
    return state, False


def _typing(state: PickerState) -> str:
    """Which field the keyboard is in."""
    return "editing" if state.editing is not None else state.focus


def _settled(before: PickerState, after: PickerState) -> PickerState:
    """``after`` with the caret at the end and the first candidate when the keyboard moved."""
    if _typing(before) == _typing(after) or (after.caret is None and after.choice == 0):
        return after
    return replace(after, caret=None, choice=0)


def paste(state: PickerState, text: str) -> PickerState:
    """Insert pasted ``text`` into the field being typed in; never replay it as keys.

    The name, the search (from the list too) and a setting being edited take
    it, without control characters; the settings pane and the discard question
    ignore it, so a space in a paste never toggles or removes a repo.
    """
    if state.outcome != "running" or state.quitting:
        return state
    clean = EditBuffer().paste(text).text
    if not clean:
        return state
    state = replace(state, error="") if state.error else state
    if state.editing is not None:
        edited = _buffer(state.editing, state.caret).paste(clean)
        return replace(state, editing=edited.text, caret=edited.cursor, choice=0)
    return _settled(state, _type(state, clean))


def _buffer(text: str, caret: int | None) -> EditBuffer:
    """``text`` as the kit edits it, the caret where the state has it (``None``: the end)."""
    return EditBuffer(text, len(text) if caret is None else caret)


def _type(state: PickerState, text: str) -> PickerState:
    """``text`` typed into the name or the search (from the list too); settings ignore it."""
    edited = _edited(state, lambda buffer: buffer.paste(text))
    return state if edited is None else edited


def _edit(key: str) -> Callable[[PickerState], PickerState]:
    """An erasing key in the list, which hands it to the search like its typing."""

    def apply(state: PickerState) -> PickerState:
        edited = _edited(state, lambda buffer: buffer.key(key))
        return state if edited is None else edited

    return apply


def _edited(
    state: PickerState, edit: Callable[[EditBuffer], EditBuffer | None]
) -> PickerState | None:
    """The name or the search after ``edit`` at the caret; ``None`` when it edits neither.

    The list has no text of its own: what it is given goes to the search, and
    the keyboard with it.
    """
    if state.focus == "selected":
        return None
    text = state.title if state.focus == "title" else state.query
    edited = edit(_buffer(text, state.caret))
    if edited is None:
        return None
    if state.focus == "title":
        return replace(state, title=edited.text, caret=edited.cursor)
    if state.focus == "search" and edited.text == state.query:  # the caret moved, no more
        return replace(state, caret=edited.cursor)
    return replace(state, focus="search", query=edited.text, caret=edited.cursor, cursor=0)


def _focus(target: Focus) -> Callable[[PickerState], PickerState]:
    def apply(state: PickerState) -> PickerState:
        if target == "list" and not visible(state):
            return state
        if target == "title" and not state.request.title_label:
            return state
        return replace(state, focus=target)

    return apply


def _clear_query(state: PickerState) -> PickerState:
    return replace(state, query="", cursor=0, focus="search")


def _list_up(state: PickerState) -> PickerState:
    if state.cursor <= 0:
        return replace(state, focus="search")
    return replace(state, cursor=state.cursor - 1)


def _list_down(state: PickerState) -> PickerState:
    last = len(visible(state)) - 1
    return replace(state, cursor=max(0, min(state.cursor + 1, last)))


def _toggle(state: PickerState) -> PickerState:
    ranked = visible(state)
    if not ranked:
        return state
    item = ranked[min(state.cursor, len(ranked) - 1)].item
    if item.id in state.selected:
        return _deselect(state, item.id)
    return replace(state, selected=(*state.selected, item.id), known={**state.known, item.id: item})


def _deselect(state: PickerState, item_id: str) -> PickerState:
    overrides = {owner: own for owner, own in state.overrides.items() if owner != item_id}
    row = (ALL, None) if state.row[0] == item_id else state.row
    selected = tuple(other for other in state.selected if other != item_id)
    return replace(state, selected=selected, overrides=overrides, row=row)


def _tab(state: PickerState) -> PickerState:
    if state.focus == "selected":
        return replace(state, focus="search")
    return replace(state, focus="selected")


def _move_row(step: int) -> Callable[[PickerState], PickerState]:
    def apply(state: PickerState) -> PickerState:
        all_rows = rows(state)
        target = all_rows[max(0, min(row_index(state) + step, len(all_rows) - 1))]
        return replace(state, row=target)

    return apply


def _set_value(state: PickerState, owner: str, key: str, value: str) -> PickerState:
    if owner == ALL:
        return replace(state, defaults={**state.defaults, key: value})
    own = {k: v for k, v in state.overrides.get(owner, {}).items() if k != key}
    if value != state.defaults[key]:
        own[key] = value
    overrides = {k: v for k, v in state.overrides.items() if k != owner}
    if own:
        overrides[owner] = own
    return replace(state, overrides=overrides)


def _cycle(step: int) -> Callable[[PickerState], PickerState]:
    def apply(state: PickerState) -> PickerState:
        owner, key = state.row
        if key is None:
            return state
        choices = setting_for(state, key).choices
        if not choices:
            return state
        current = setting_value(state, owner, key)
        index = choices.index(current) if current in choices else -1
        return _set_value(state, owner, key, choices[(index + step) % len(choices)])

    return apply


def _activate(state: PickerState) -> PickerState:
    owner, key = state.row
    if owner == CREATE:
        return _confirm(state)
    if key is None:
        return state
    if setting_for(state, key).choices:
        return _cycle(1)(state)
    return replace(state, editing=setting_value(state, owner, key))


def _remove_row_owner(state: PickerState) -> PickerState:
    owner, key = state.row
    if key is None and owner not in (ALL, CREATE):
        return _deselect(state, owner)
    return state


def _edit_key(state: PickerState, key: str) -> PickerState:
    buffer = state.editing or ""
    owner, setting_key = state.row
    if key == "enter" or key == "ctrl-s":
        assert setting_key is not None
        committed = replace(_set_value(state, owner, setting_key, buffer.strip()), editing=None)
        return _confirm(committed) if key == "ctrl-s" else committed
    if key == "esc":
        return replace(state, editing=None)
    if key == "ctrl-c":
        return _ctrl_c(replace(state, editing=None))
    if key in ("tab", "up", "down"):
        candidates = completions(state)
        if not candidates:
            return state
        choice = min(state.choice, len(candidates) - 1)
        if key == "tab":
            return replace(state, editing=candidates[choice], caret=None, choice=0)
        step = 1 if key == "down" else -1
        return replace(state, choice=max(0, min(choice + step, len(candidates) - 1)))
    edited = _buffer(buffer, state.caret).key(key)
    if edited is None:
        return state
    choice = state.choice if edited.text == buffer else 0  # new text, new candidates
    return replace(state, editing=edited.text, caret=edited.cursor, choice=choice)


def _confirm(state: PickerState) -> PickerState:
    label, validate = state.request.title_label, state.request.validate_title
    if label:
        title = state.title.strip()
        problem = f"{label} is required" if not title else validate(title) if validate else None
        if problem:
            return replace(state, focus="title", error=problem)
    if not state.selected and not state.request.allow_empty:
        return replace(state, error="select at least one item")
    return replace(state, outcome="confirmed")


def back(state: PickerState) -> PickerState:
    """Esc nothing else wanted: cancel, after asking when a selection would be lost.

    Like a key, it dismisses the error on screen and is ignored once decided.
    """
    if state.outcome != "running":
        return state
    return _leave(replace(state, error=""), interrupt=False)


def _ctrl_c(state: PickerState) -> PickerState:
    return _leave(state, interrupt=True)


def _leave(state: PickerState, *, interrupt: bool) -> PickerState:
    if not state.selected:
        return replace(state, outcome="interrupted" if interrupt else "cancelled")
    return replace(state, quitting=True, interrupting=interrupt)


def _answer_quit(state: PickerState, key: str) -> PickerState:
    if key == "ctrl-c":
        return replace(state, outcome="interrupted")
    if key in ("y", "Y"):
        return replace(state, outcome="interrupted" if state.interrupting else "cancelled")
    return replace(state, quitting=False, interrupting=False)


_Action = Callable[[PickerState], PickerState]

_GLOBAL: dict[str, _Action] = {"tab": _tab, "ctrl-s": _confirm, "ctrl-c": _ctrl_c}

#: The name and the search take every key the kit's buffer edits with (see :func:`_pressed`),
#: so only what a focus does besides editing is listed here; the list hands the keys that
#: erase to the search, like its typing.
_BY_FOCUS: dict[Focus, dict[str, _Action]] = {
    "title": {
        "enter": _focus("search"),
        "down": _focus("search"),
    },
    "search": {
        "down": _focus("list"),
        "enter": _focus("list"),
        "up": _focus("title"),
    },
    "list": {
        "up": _list_up,
        "down": _list_down,
        " ": _toggle,
        "enter": _toggle,
        "/": _focus("search"),
        "backspace": _edit("backspace"),
        "ctrl-u": _edit("ctrl-u"),
        "ctrl-w": _edit("ctrl-w"),
    },
    "selected": {
        "up": _move_row(-1),
        "down": _move_row(1),
        "left": _cycle(-1),
        "right": _cycle(1),
        "enter": _activate,
        " ": _remove_row_owner,
        "delete": _remove_row_owner,
    },
}
