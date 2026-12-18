"""Format rendering: structured/raw/pipe encoders and Rich terminal output.

This module owns *what output looks like* (the format renderers plus the
pure format helpers) and imports nothing of ``ui.py``, which owns
*interaction* (``Terminal``: prompts, confirmations, screens) and renders
through it.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, TextIO

import yaml
from rich import box
from rich.cells import cell_len
from rich.color import ColorSystem
from rich.console import Console
from rich.errors import StyleSyntaxError
from rich.style import Style
from rich.table import Table
from rich.text import Span, Text

from untaped.runtime.theme import STATUS_COLORS, OutputFormat
from untaped.sdk._pipe import PIPE_ENVELOPE_VERSION, PIPE_MARKER_KEY
from untaped.sdk._streams import stream_is_tty
from untaped.sdk._theme import DEFAULT_SYMBOLS, BorderStyle, ThemeSpec
from untaped.sdk.fields import MarkedCell

if TYPE_CHECKING:
    from rich.markdown import Markdown

MessageKind = Literal["success", "warning", "error", "info"]

Row = dict[str, object]


def render_collection(
    rows: Sequence[Row],
    *,
    fmt: OutputFormat,
    columns: list[str] | None,
    theme: ThemeSpec,
    colorize: bool,
    kind: str | None = None,
) -> str:
    """Render ``rows`` in ``fmt``: a table or list for humans, else a structured encoding."""
    parsed = _parse_columns(columns)
    if fmt == "raw":
        return _format_raw(rows, parsed)
    if fmt == "pipe":
        return _format_pipe(rows, kind)

    selected = _select_rows(rows, parsed)
    if fmt == "json":
        return json.dumps(selected, default=_json_default)
    if fmt == "yaml":
        return _dump_yaml(selected)
    if fmt == "table":
        if theme.collection_view == "list":
            return _format_records_as_lines(selected, theme=theme, colorize=colorize)
        return _format_table(selected, theme, colorize=colorize)

    raise ValueError(f"unknown format: {fmt!r}")


def render_detail(
    record: Row,
    *,
    fmt: OutputFormat,
    columns: list[str] | None,
    theme: ThemeSpec,
    colorize: bool,
    kind: str | None = None,
) -> str:
    """Render one ``record`` in ``fmt``; ``raw`` prints its first selected field."""
    parsed = _parse_columns(columns)
    if fmt == "pipe":
        return _format_pipe([record], kind)
    selected = _select_record(record, parsed)
    if fmt == "raw":
        if not selected:
            return ""
        first_key = next(iter(selected))
        return _render_cell(selected.get(first_key, ""))
    if fmt == "json":
        return json.dumps(selected, default=_json_default)
    if fmt == "yaml":
        return _dump_yaml(selected)
    if fmt == "table":
        if theme.detail_view == "table":
            rows: list[Row] = [
                {"field": key, "value": _table_cell(value)} for key, value in selected.items()
            ]
            return _format_table(rows, theme, colorize=colorize)
        return _format_record_as_lines(selected, theme=theme, colorize=colorize)

    raise ValueError(f"unknown format: {fmt!r}")


def render_message(
    kind: MessageKind,
    text: str,
    *,
    theme: ThemeSpec,
    colorize: bool,
) -> str:
    """A ``kind`` message line: the theme's symbol, a ``warning:``/``error:`` label, ``text``."""
    symbol = theme.symbols.get(kind, DEFAULT_SYMBOLS[kind])
    prefix = f"{symbol} " if symbol else ""
    label = f"{kind}: " if kind in {"warning", "error"} else ""
    rendered = f"{prefix}{label}{printable(text)}"
    style = _role_style(theme, kind, colorize=colorize)
    if style is None:
        return rendered
    # Each line styled as is: a message (a diff, a tab-joined preview) is never
    # wrapped or tab-expanded. A role Rich cannot parse styles nothing.
    try:
        ansi = Style.parse(style)
    except StyleSyntaxError:
        return rendered
    return "\n".join(
        ansi.render(line, color_system=ColorSystem.STANDARD) if line else line
        for line in rendered.split("\n")
    )


class _YamlDumper(yaml.SafeDumper):
    """Safe YAML dumper that renders unknown types instead of raising."""


def _represent_fallback(dumper: yaml.SafeDumper, value: object) -> yaml.Node:
    if isinstance(value, Enum):
        return dumper.represent_data(value.value)
    return dumper.represent_str(str(value))


def _represent_datetime(dumper: yaml.SafeDumper, value: datetime) -> yaml.Node:
    return dumper.represent_str(_utc(value))


def _utc(value: datetime) -> str:
    """A ``datetime`` in a plain row, as records render theirs (``…Z``, microseconds kept)."""
    from untaped.sdk.records import format_utc  # noqa: PLC0415 - keep pydantic off render imports

    return format_utc(value)


def _json_default(value: object) -> str:
    return _utc(value) if isinstance(value, datetime) else str(value)


_YamlDumper.add_representer(None, _represent_fallback)  # type: ignore[arg-type]
_YamlDumper.add_representer(datetime, _represent_datetime)


def _dump_yaml(data: object) -> str:
    return yaml.dump(data, Dumper=_YamlDumper, sort_keys=False, default_flow_style=False).rstrip()


def _parse_columns(columns: list[str] | None) -> list[tuple[str, list[str]]] | None:
    return [(c, c.split(".")) for c in columns] if columns else None


def _select_rows(rows: Sequence[Row], parsed: list[tuple[str, list[str]]] | None) -> list[Row]:
    if parsed is None:
        return list(rows)
    return [_select_record(row, parsed) for row in rows]


def _select_record(record: Row, parsed: list[tuple[str, list[str]]] | None) -> Row:
    if parsed is None:
        return dict(record)
    return {name: _column_value(record, name, segments) for name, segments in parsed}


def _column_value(row: Mapping[str, Any], name: str, segments: list[str]) -> Any:
    return row[name] if name in row else _resolve_path(row, segments)


def column_value(row: Mapping[str, Any], name: str) -> Any:
    """The value ``--columns name`` selects from ``row``.

    A whole key (``has-file:release.txt``) wins over a dotted path
    (``owner.login``); a missing path is ``None``.
    """
    return _column_value(row, name, name.split("."))


def _format_raw(rows: Sequence[Row], parsed: list[tuple[str, list[str]]] | None) -> str:
    if not rows:
        return ""
    if parsed is None:
        first_key = next(iter(rows[0]))
        return "\n".join(_render_cell(row.get(first_key, "")) for row in rows)
    return "\n".join(
        "\t".join(_render_cell(_column_value(row, name, segments)) for name, segments in parsed)
        for row in rows
    )


def _format_pipe(rows: Sequence[Row], kind: str | None) -> str:
    """Render rows as the self-describing NDJSON ``pipe`` envelope (full records)."""
    return "\n".join(
        json.dumps(
            {PIPE_MARKER_KEY: PIPE_ENVELOPE_VERSION, "kind": kind, "record": dict(row)},
            default=_json_default,
        )
        for row in rows
    )


def _format_table(rows: Sequence[Row], theme: ThemeSpec, *, colorize: bool) -> str:
    """A themed table."""
    if not rows:
        return ""
    compact = theme.density == "compact"
    box_style = resolve_box(theme.border)
    table = Table(
        show_header=True,
        header_style=_role_style(theme, "header", colorize=colorize) or "",
        border_style=_role_style(theme, "border", colorize=colorize),
        box=box_style,
        padding=(0, 0) if compact else (0, 1),
    )
    columns = list(dict.fromkeys(key for row in rows for key in row))
    cells = [[_table_cell(row.get(col)) for col in columns] for row in rows]
    # A cell too wide for its column is cut, so a row stays one line; an
    # explanation (why a row failed) and a ``Whole`` field wrap instead.
    words = [_longest_whole_word(texts[i] for texts in cells) for i in range(len(columns))]
    wraps = [col in _WRAPPED_COLUMNS or word > 0 for col, word in zip(columns, words, strict=True)]
    overhead = len(columns) * (0 if compact else 2) + (len(columns) + 1 if box_style else 0)
    widths = _fit_widths(columns, cells, wraps, words, budget=_output_size()[0] - overhead)
    for i, (col, width, wrap) in enumerate(zip(columns, widths, wraps, strict=True)):
        table.add_column(
            Text(printable(col)),
            width=width,
            no_wrap=not wrap,
            overflow="fold" if wrap else "ellipsis",
        )
        if width is not None and not wrap:
            for texts in cells:
                texts[i] = _cut(texts[i], width)
    value_style = _role_style(theme, "value", colorize=colorize)
    for row, texts in zip(rows, cells, strict=True):
        table.add_row(
            *[
                _styled_text(
                    text,
                    _status_style(theme, row.get(col), colorize=colorize) or value_style,
                )
                for col, text in zip(columns, texts, strict=True)
            ]
        )
    return _render_rich(table, colorize=colorize)


#: Columns explaining a row (why it failed or was skipped): wrapped, never cut.
_WRAPPED_COLUMNS = frozenset({"detail", "message", "hint"})


def _longest_whole_word(cells: Iterable[str]) -> int:
    """The width of the longest word in the ``cells`` of a field marked ``Whole`` (0: none is)."""
    return max(
        (
            cell_len(word)
            for cell in cells
            if isinstance(cell, MarkedCell) and cell.whole
            for word in cell.split()
        ),
        default=0,
    )


def _cut(text: str, width: int) -> str:
    """``text`` as a cut column ``width`` wide shows it.

    One word (a path, a name, a URL) loses its middle, so both ends show: the
    root and the file name, what tells two rows apart. Several words are left
    to Rich, which cuts their end.
    """
    if cell_len(text) <= width or " " in text:
        return text
    kept = max(width - 1, 0)
    head = _fitting(text, kept // 2)
    return f"{head}…{_fitting(reversed(text), kept - cell_len(head))[::-1]}"


def _fitting(chars: Iterable[str], room: int) -> str:
    """The leading ``chars`` that fit in ``room`` terminal cells."""
    taken: list[str] = []
    for char in chars:
        room -= cell_len(char)
        if room < 0:
            break
        taken.append(char)
    return "".join(taken)


#: How narrow a column may get while another can still give way: the first
#: identifies the row, any other keeps short values (``updated``) whole.
_FIRST_ROOM = 40
_ROOM = 10
#: The room a wrapped column keeps of what the columns being cut share.
_WRAPPED_ROOM = 30


def _fit_widths(
    columns: list[str],
    cells: list[list[str]],
    wraps: list[bool],
    words: list[int],
    *,
    budget: int,
) -> list[int | None]:
    """Column widths that fit ``budget`` by narrowing only the widest columns.

    Every column wider than a common cap is narrowed to it, the cap being the
    largest that fits; a column that fits under it keeps its whole width. A
    column keeps at least its room (40 for the first, 10 for any other) while
    that fits, else as much of it as fits for every column, and at least its
    header. A wrapped column (``wraps``) loses no text by narrowing, so no
    column that fits is cut for it: of what the columns cut anyway share, it
    first takes the room of its longest whole word (``words``), where that
    fits, so a path or a command's argument stays in one piece, then up to
    30. ``None`` keeps a column's natural width (everything fits, or nothing
    can: then a wrapped column still gets its header's).
    """
    if not columns:
        return []
    natural = [
        max(cell_len(col), *(cell_len(texts[i]) for texts in cells))
        for i, col in enumerate(columns)
    ]
    if sum(natural) <= budget:
        return [None] * len(columns)
    headers = [cell_len(col) for col in columns]
    rooms = [max(header, _FIRST_ROOM if i == 0 else _ROOM) for i, header in enumerate(headers)]
    for tenths in range(10, -1, -1):
        # Shrink every room toward its header until the floors fit.
        floor = [
            min(width, header + (room - header) * tenths // 10)
            for width, header, room in zip(natural, headers, rooms, strict=True)
        ]
        if sum(floor) <= budget:
            break
    else:
        # Not even the headers fit: Rich narrows every column alike, and a
        # wrapped one with no width of its own would be squeezed to nothing.
        return [header if wrap else None for header, wrap in zip(headers, wraps, strict=True)]
    cap = _widest_cap(natural, floor, budget=budget)
    floor = [width if width <= cap else low for width, low in zip(natural, floor, strict=True)]
    for i, word in enumerate(words):
        if word > floor[i] and sum(floor) - floor[i] + word <= budget:
            floor[i] = word
    for room in range(_WRAPPED_ROOM, _ROOM, -1):
        roomier = [
            max(low, min(width, room)) if wrap else low
            for width, low, wrap in zip(natural, floor, wraps, strict=True)
        ]
        if sum(roomier) <= budget:
            floor = roomier
            break
    cap = _widest_cap(natural, floor, budget=budget)
    return [max(low, min(width, cap)) for width, low in zip(natural, floor, strict=True)]


def _widest_cap(natural: list[int], floor: list[int], *, budget: int) -> int:
    """The largest cap on column widths (never below ``floor``) within ``budget``."""

    def total(cap: int) -> int:
        return sum(max(low, min(width, cap)) for width, low in zip(natural, floor, strict=True))

    low, high = 0, max(natural)
    while low < high:
        cap = (low + high + 1) // 2
        low, high = (cap, high) if total(cap) <= budget else (low, cap - 1)
    return low


def _format_records_as_lines(
    rows: Sequence[Row],
    *,
    theme: ThemeSpec,
    colorize: bool,
) -> str:
    return "\n\n".join(_format_record_as_lines(row, theme=theme, colorize=colorize) for row in rows)


def _format_record_as_lines(record: Row, *, theme: ThemeSpec, colorize: bool) -> str:
    return "\n".join(
        _format_record_line(key, value, theme=theme, colorize=colorize)
        for key, value in record.items()
    )


def _format_record_line(key: str, value: object, *, theme: ThemeSpec, colorize: bool) -> str:
    key_style = _role_style(theme, "key", colorize=colorize)
    value_style = _status_style(theme, value, colorize=colorize) or _role_style(
        theme, "value", colorize=colorize
    )
    rendered_value = _flat(value)
    if key_style is None and value_style is None:
        return f"{printable(key)}: {rendered_value}"
    line = Text()
    line.append(key, style=key_style)
    line.append(": ")
    line.append(rendered_value, style=value_style)
    return render_styled(line, colorize=colorize)


def resolve_box(border: BorderStyle) -> box.Box | None:
    """The Rich box a theme's ``border`` names; ``None`` for ``none`` (no frame)."""
    if border == "rounded":
        return box.ROUNDED
    if border == "square":
        return box.SQUARE
    if border == "ascii":
        return box.ASCII
    if border == "none":
        return None
    raise ValueError(f"unknown border style: {border!r}")


def _resolve_path(row: Mapping[str, Any], segments: list[str]) -> Any:
    value: Any = row
    for key in segments:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value


def _render_cell(value: Any) -> str:
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, list) and all(_is_scalar(v) for v in value):
        return ", ".join("" if v is None else str(v) for v in value)
    return "" if value is None else str(value)


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def _table_cell(value: Any) -> str:
    """One table cell: flat, single-line text a human scans across a row.

    Only the ``table`` format uses it; json, yaml, raw and pipe keep values
    verbatim. Mappings flatten to ``key=value`` pairs, empty containers are
    blank, floats keep two decimals, a boolean is ``true`` or ``false``, a UTC
    timestamp shows to the second, and whitespace runs (newlines included)
    collapse to one space. A record's marks
    (``Duration``, ``ObjectName``, ...) have shaped its cells before this.
    """
    if isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    text = printable(" ".join(_flat_text(value).split()))
    if isinstance(value, MarkedCell):
        return MarkedCell(text, value.role, whole=value.whole)
    return text


#: An RFC 3339 UTC timestamp with a fraction, as records and plain rows render one.
_UTC_FRACTION_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})\.[0-9]+Z")


def _flat(value: Any) -> str:
    """A value as table or list-view text: flat, with timestamps to the second
    and booleans in lower case.

    Control characters show escaped (:func:`printable`): a value someone else
    wrote, such as a ticket summary, never drives the terminal.
    """
    return printable(_flat_text(value))


def _flat_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"  # as YAML and the config file write it
    if isinstance(value, datetime):
        value = _utc(value)
    if isinstance(value, str) and (match := _UTC_FRACTION_RE.fullmatch(value)):
        return f"{match[1]}Z"
    if isinstance(value, Mapping):
        return ", ".join(f"{key}={text}" for key, text in _flat_pairs(value, prefix=""))
    if isinstance(value, list | tuple):
        separator = "; " if any(isinstance(item, Mapping) for item in value) else ", "
        return separator.join(text for item in value if (text := _flat_text(item)))
    return _render_cell(value)


def _flat_pairs(mapping: Mapping[str, Any], *, prefix: str) -> Iterator[tuple[str, str]]:
    for key, value in mapping.items():
        if isinstance(value, Mapping):
            yield from _flat_pairs(value, prefix=f"{prefix}{key}.")
        elif text := _flat_text(value):
            yield f"{prefix}{key}", text


def _status_style(theme: ThemeSpec, value: Any, *, colorize: bool) -> str | None:
    """A cell's role colour: the one its field's ``Status`` gave its word, if any."""
    if not colorize or not isinstance(value, MarkedCell) or value.role is None:
        return None
    return status_role_style(theme, value.role)


def status_role_style(theme: ThemeSpec, role: str) -> str | None:
    """The style of the ``success``/``warning``/``error`` role, green/yellow/red by default.

    A role the theme sets to ``""`` turns the color off.
    """
    style = theme.color_roles.get(role, STATUS_COLORS[role])
    return style or None


def _role_style(theme: ThemeSpec, role: str, *, colorize: bool) -> str | None:
    if not colorize:
        return None
    return theme.color_roles.get(role)


def should_colorize(stream: TextIO) -> bool:
    """Decide whether to emit ANSI color for ``stream``.

    Precedence (the de-facto cross-tool convention):

    1. ``NO_COLOR`` set to any non-empty value → never color (opt-out wins).
    2. ``FORCE_COLOR`` set to any non-empty value → always color.
    3. Otherwise auto-detect from ``stream.isatty()``.

    Color is on/off only; ``FORCE_COLOR``'s 1/2/3 depth levels are not honoured.
    """
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return stream_is_tty(stream)


def render_styled(text: Text | str, *, colorize: bool, truncate: bool = False) -> str:
    """Render one Rich ``Text`` line (a plain ``str`` is taken literally).

    ANSI styling is kept only when ``colorize``; the line wraps at the
    terminal width (never when output is not a terminal), or with
    ``truncate`` ends in an ellipsis there instead, and carries no trailing
    newline.
    """
    return _render_rich(
        printable_text(text) if isinstance(text, Text) else Text(printable(text)),
        colorize=colorize,
        truncate=truncate,
    )


#: C0 controls but tab and newline, DEL and C1 controls: what can drive a terminal.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
#: The same, but a colour or text-style sequence (SGR) is kept whole.
_CONTROL_BUT_SGR_RE = re.compile(r"(\x1b\[[0-9;:]*m)|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def printable(text: str, *, colors: bool = False) -> str:
    """``text`` with every control character but tab and newline shown escaped (``\\x1b``).

    Human output (tables, list views, messages) passes server and repository
    text through it, so an escape sequence in a value is shown, never run by
    the terminal. Structured and raw output keep values verbatim. ``colors``
    keeps colour and text-style sequences, for a relayed log that has them.
    """
    text = text.replace("\r\n", "\n")
    if not colors:
        return _CONTROL_RE.sub(_escaped, text)
    return _CONTROL_BUT_SGR_RE.sub(lambda match: match[1] or _escaped(match), text)


def _escaped(match: re.Match[str]) -> str:
    return f"\\x{ord(match[0]):02x}"


def printable_text(text: Text) -> Text:
    """A Rich ``text`` with :func:`printable`'s escaping, every span's style kept."""
    if not _CONTROL_RE.search(text.plain):
        return text
    cuts = sorted({span.start for span in text.spans} | {span.end for span in text.spans})
    escaped = text.blank_copy()
    for part in text.divide(cuts):
        # Cut at every span edge, each part's spans cover it whole.
        piece = printable(part.plain)
        escaped.append_text(
            Text(piece, style=part.style, spans=[Span(0, len(piece), s.style) for s in part.spans])
        )
    return escaped


def _styled_text(value: str, style: str | None) -> Text:
    if style is None:
        return Text(value)
    return Text(value, style=style)


#: Rich needs a width; output that is not a terminal gets one no line reaches.
_UNBOUNDED_WIDTH = 1_000_000


def output_width() -> int | None:
    """The width styled output wraps at: ``COLUMNS`` or the terminal's; ``None`` when unbounded."""
    width = _output_size()[0]
    return None if width == _UNBOUNDED_WIDTH else width


def _output_size() -> tuple[int, int]:
    """``COLUMNS``, else the terminal's size, else (piped) no wrapping at all."""
    size = shutil.get_terminal_size(fallback=(0, 0))
    if size.columns <= 0:
        return _UNBOUNDED_WIDTH, 25
    return size.columns, size.lines if size.lines > 0 else 25


def render_markdown(text: str, *, colorize: bool) -> str:
    """Markdown ``text`` as Rich renders it at a terminal (``untaped docs``), to its width."""
    from rich.markdown import Markdown  # noqa: PLC0415 - only the docs pages pay for it

    return _render_rich(Markdown(text), colorize=colorize)


def _render_rich(
    renderable: Table | Text | Markdown, *, colorize: bool, truncate: bool = False
) -> str:
    buf = io.StringIO()
    # An explicit height too: with only a width Rich pins a TERM=dumb terminal to 80.
    width, height = _output_size()
    Console(
        file=buf,
        force_terminal=colorize,
        color_system="standard" if colorize else None,
        no_color=not colorize,
        width=width,
        height=height,
    ).print(
        renderable,
        # Console.print re-wraps a Text by its own flags, not the Text's.
        no_wrap=truncate or None,
        overflow="ellipsis" if truncate else None,
    )
    return buf.getvalue().rstrip()
