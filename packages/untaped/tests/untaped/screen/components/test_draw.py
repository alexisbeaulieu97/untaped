"""The shared drawing helpers: styles from roles, exact-width rows, windows, the edit buffer."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType

import pytest
from rich.cells import cell_len
from rich.style import Style
from rich.text import Text

from core_test_support.screen.gallery import render_styled
from untaped.runtime.theme import BUILTIN_THEMES
from untaped.screen.components.box import field_box
from untaped.screen.components.draw import (
    divider,
    inner_width,
    marked_window,
    note_lines,
    option_row,
    role_style,
    text_line,
    window_lines,
    window_start,
)
from untaped.screen.components.paths import MAX_CANDIDATES, MAX_SCANNED, complete_paths
from untaped.screen.components.text import EditBuffer
from untaped.screen.core import Frame
from untaped.sdk._theme import ThemeSpec

DEFAULT = Frame(60, 20, BUILTIN_THEMES["default"])
_MATCH = Style(bold=True, underline=True)  # the default ``screen.match`` role


def test_role_style_layers_roles_left_to_right() -> None:
    style = role_style(DEFAULT, "screen.highlight", "screen.success")

    assert style.bold  # from the highlight
    assert style.bgcolor is not None  # the highlight's fill stays
    assert (
        style.color == role_style(DEFAULT, "screen.success").color
    )  # the later role's text colour


def test_role_style_ignores_a_role_the_user_set_to_nonsense() -> None:
    theme = ThemeSpec(color_roles={"screen.accent": "no such style"})

    assert role_style(Frame(40, 10, theme), "screen.accent") == Style.null()


def test_role_style_refuses_a_name_that_is_no_screen_role() -> None:
    with pytest.raises(ValueError, match="unknown screen color role"):
        role_style(DEFAULT, "header")


def test_inner_width_leaves_room_for_the_border_and_padding_only_with_a_box() -> None:
    assert inner_width(DEFAULT, 40) == 36
    assert inner_width(DEFAULT, None) == 56
    assert inner_width(Frame(60, 20, BUILTIN_THEMES["quiet"]), 40) == 40
    assert inner_width(DEFAULT, 2) == 1


def test_the_divider_uses_the_themes_horizontal_and_is_absent_without_a_box() -> None:
    assert divider(DEFAULT, 5) == Text("─────")
    assert divider(Frame(60, 20, BUILTIN_THEMES["plain"]), 5) == Text("-----")
    assert divider(Frame(60, 20, BUILTIN_THEMES["quiet"]), 5) is None


@pytest.mark.parametrize(
    ("total", "current", "size", "start"),
    [(10, 0, 5, 0), (10, 5, 5, 3), (10, 9, 5, 5), (3, 1, 5, 0)],
)
def test_window_start_keeps_the_current_row_inside_the_window(
    total: int, current: int, size: int, start: int
) -> None:
    assert window_start(total, current, size) == start


@pytest.mark.parametrize(
    ("total", "cursor", "rows", "shown", "above", "below"),
    [
        (5, 4, 8, range(5), 0, 0),  # all of it fits: no marker
        (6, 5, 6, range(6), 0, 0),
        (20, 0, 6, range(5), 0, 15),  # at the top: the last slot says what is below
        (20, 3, 6, range(5), 0, 15),
        (20, 4, 6, range(2, 6), 2, 14),  # in the middle: a marker at either end
        (20, 16, 6, range(14, 18), 14, 2),
        (20, 17, 6, range(15, 20), 15, 0),  # at the end: the first slot says what is above
        (20, 19, 6, range(15, 20), 15, 0),
        (20, 10, 3, range(10, 11), 10, 9),  # the smallest window that holds both markers
        (20, 10, 2, range(9, 11), 0, 0),  # too short for a marker: the rows alone
        (20, 10, 1, range(10, 11), 0, 0),
    ],
)
def test_a_marked_window_gives_a_slot_to_each_side_that_hides_rows(
    total: int, cursor: int, rows: int, shown: range, above: int, below: int
) -> None:
    assert marked_window(total, cursor, rows) == (shown, above, below)
    assert cursor in shown
    assert len(shown) + bool(above) + bool(below) <= rows


def test_a_marker_never_stands_for_one_row_alone() -> None:
    for total in range(1, 30):
        for rows in range(3, 12):
            for cursor in range(total):
                shown, above, below = marked_window(total, cursor, rows)
                assert above != 1 and below != 1
                assert above == shown.start and below == total - shown.stop
                assert cursor in shown
                assert len(shown) + bool(above) + bool(below) == min(rows, total)


def test_window_lines_draws_the_rows_between_the_markers() -> None:
    built: list[int] = []

    def row(index: int) -> Text:
        built.append(index)
        return Text(f"row {index}")

    drawn = window_lines(DEFAULT, 12, 20, 9, 5, row)

    assert [line.plain.rstrip() for line in drawn] == [
        "… 8 more",
        "row 8",
        "row 9",
        "row 10",
        "… 9 more",
    ]
    assert built == [8, 9, 10]  # only the rows on screen are built
    assert drawn[0].cell_len == 12
    assert drawn[0].style == role_style(DEFAULT, "screen.muted")


def test_window_lines_uses_the_themes_ellipsis_and_cuts_a_marker_to_the_width() -> None:
    plain = Frame(60, 20, BUILTIN_THEMES["plain"])

    drawn = window_lines(plain, 12, 20, 0, 4, lambda index: Text(f"row {index}"))
    narrow = window_lines(DEFAULT, 6, 2000, 0, 4, lambda index: Text(f"row {index}"))

    assert drawn[-1].plain.rstrip() == "... 17 more"
    assert narrow[-1].cell_len == 6


def test_a_list_that_fits_is_drawn_whole_without_a_marker() -> None:
    drawn = window_lines(DEFAULT, 12, 3, 1, 5, lambda index: Text(f"row {index}"))

    assert [line.plain for line in drawn] == ["row 0", "row 1", "row 2"]


@pytest.mark.parametrize("inner", [40, 20, 12, 8, 4, 1])
def test_an_option_row_is_exactly_as_wide_as_it_is_given(inner: int) -> None:
    row = option_row(
        DEFAULT,
        inner,
        lead=[("▶", Style()), (" ", Style())],
        label="a long label that does not fit",
        label_style=Style(),
        trail="detail",
    )

    assert row.cell_len == inner


def test_an_option_row_right_aligns_its_trail_and_drops_it_when_it_does_not_fit() -> None:
    wide = option_row(DEFAULT, 20, label="name", label_style=Style(), trail="detail")
    assert wide.plain == "name" + " " * 10 + "detail"
    narrow = option_row(DEFAULT, 8, label="name", label_style=Style(), trail="detail")
    assert narrow.plain == "name    "


def test_a_trail_the_row_cannot_do_without_is_kept_and_the_label_cut_around_it() -> None:
    row = option_row(DEFAULT, 14, label="a long value here", label_style=Style(), trail="v")

    assert row.plain == "a long valu… v"


@pytest.mark.parametrize(
    ("inner", "drawn"),
    [
        (44, "acme/widgets-api      the widgets of the API"),  # both, the detail on the right
        (30, "acme/widgets-api the widgets …"),  # the detail is cut, not the label
        (22, "acme/widgets-api the …"),
        (21, "acme/widgets-api     "),  # too little of the detail would show: none does
        (16, "acme/widgets-api"),
        (10, "acme/widg…"),  # only now is the label cut
    ],
)
def test_a_label_first_row_cuts_and_then_drops_its_detail_before_its_label(
    inner: int, drawn: str
) -> None:
    row = option_row(
        DEFAULT,
        inner,
        label="acme/widgets-api",
        label_style=Style(),
        trail="the widgets of the API",
        label_first=True,
    )

    assert row.plain == drawn
    assert row.cell_len == inner


def test_a_cut_detail_keeps_its_style_and_the_plain_ellipsis_counts_its_cells() -> None:
    plain = Frame(40, 20, BUILTIN_THEMES["plain"])
    muted = Style(dim=True)
    row = option_row(
        plain, 24, label="acme/api", label_style=Style(), trail="a description of it",
        trail_style=muted, label_first=True,
    )  # fmt: skip

    assert row.plain == "acme/api a descriptio..."
    assert [row.plain[span.start : span.end] for span in row.spans if span.style == muted] == [
        "a descriptio..."
    ]


def test_an_option_row_fills_its_whole_width_with_the_base_style() -> None:
    base = Style(bgcolor="blue")
    row = option_row(DEFAULT, 10, label="ab", label_style=Style(bold=True), base=base)

    assert row.style == base
    assert row.plain == "ab        "


def test_an_empty_focused_line_reverses_the_first_placeholder_character() -> None:
    focused = text_line(DEFAULT, 20, "", 0, focused=True, placeholder="name")
    assert focused.plain.rstrip() == "name"
    assert any(span.style and "reverse" in str(span.style) for span in focused.spans)
    assert text_line(DEFAULT, 20, "", 0, focused=False).plain == " " * 20


def _themed(**roles: str) -> Frame:
    spec = BUILTIN_THEMES["default"]
    return Frame(60, 20, spec.model_copy(update={"color_roles": {**spec.color_roles, **roles}}))


def _carets(line: Text) -> list[Style]:
    """The styles of the spans that sit on the caret's character."""
    return [span.style for span in line.spans if not isinstance(span.style, str)]


@pytest.mark.parametrize("text", ["", "abc"])
def test_a_theme_that_overrides_the_caret_role_changes_the_caret_style(text: str) -> None:
    plain = text_line(DEFAULT, 20, text, 1 if text else 0, focused=True, placeholder="name")
    themed = text_line(
        _themed(**{"screen.caret": "underline"}),
        20,
        text,
        1 if text else 0,
        focused=True,
        placeholder="name",
    )

    assert any(style.reverse for style in _carets(plain))
    assert not any(style.reverse for style in _carets(themed))
    assert any(style.underline for style in _carets(themed))


def test_the_default_caret_is_the_reversed_text_colour() -> None:
    assert role_style(DEFAULT, "screen.caret") == Style(reverse=True)
    assert role_style(DEFAULT, "screen.emphasis") == Style(bold=True)
    assert role_style(DEFAULT, "screen.match") == _MATCH


def test_the_edit_buffer_clamps_and_edits() -> None:
    assert EditBuffer("abc", 9) == EditBuffer("abc", 3)
    assert EditBuffer("abc", -2).cursor == 0
    buffer = EditBuffer("ab", 1)
    assert buffer.key("x") == EditBuffer("axb", 2)
    assert buffer.key("backspace") == EditBuffer("b", 0)
    assert buffer.key("delete") == EditBuffer("a", 1)
    assert buffer.key("home") == EditBuffer("ab", 0)
    assert buffer.key("end") == EditBuffer("ab", 2)
    assert buffer.key("ctrl-u") == EditBuffer()
    assert buffer.key("enter") is None
    assert buffer.key("ctrl-r") is None
    assert buffer.key("é") == EditBuffer("aéb", 2)


def test_the_edit_buffer_filters_what_a_number_may_hold() -> None:
    assert EditBuffer().key("a", allowed="123") == EditBuffer()
    assert EditBuffer().paste("123\n", allowed="123") == EditBuffer("123", 3)  # a trailing break
    assert EditBuffer("a", 1).paste(" 12 ", allowed="123") == EditBuffer("a12", 3)


def test_field_box_labels_the_top_border_and_puts_help_below() -> None:
    segments = render_styled(
        field_box(DEFAULT, "Name", Text("body"), help="Some help.", width=20), width=30
    )
    text = "".join(segment.text for segment in segments)

    assert text.splitlines()[0].startswith("╭─ Name ")
    assert "Some help." in text.splitlines()[-1]


def test_field_box_wraps_a_long_note_within_its_own_width() -> None:
    segments = render_styled(
        field_box(DEFAULT, "N", Text("b"), help="word " * 10, width=20), width=40
    )
    rows = "".join(segment.text for segment in segments).splitlines()

    assert max(cell_len(row.rstrip()) for row in rows) <= 20
    assert len(rows) > 4


def test_complete_paths_is_capped_and_survives_a_missing_directory(tmp_path: Path) -> None:
    for index in range(MAX_CANDIDATES + 5):
        (tmp_path / f"f{index:03d}").write_text("")

    assert len(complete_paths(f"{tmp_path}/f")) == MAX_CANDIDATES
    assert complete_paths(f"{tmp_path}/nope/f") == ()
    assert complete_paths("") == ()


def test_a_number_paste_is_all_or_nothing_and_trims_its_surroundings() -> None:
    assert EditBuffer("1", 1).paste("1.5", allowed="0123456789") == EditBuffer("1", 1)
    assert EditBuffer("1", 1).paste("1,000", allowed="0123456789") == EditBuffer("1", 1)
    assert EditBuffer().paste("1 000", allowed="0123456789 ") == EditBuffer("1 000", 5)
    assert EditBuffer().paste("1\n2", allowed="0123456789") == EditBuffer()  # an inner break


def test_ctrl_w_removes_the_word_before_the_caret_and_the_spaces_after_it() -> None:
    assert EditBuffer("one two ", 8).key("ctrl-w") == EditBuffer("one ", 4)
    assert EditBuffer("one two   ", 10).key("ctrl-w") == EditBuffer("one ", 4)
    assert EditBuffer("one two", 7).key("ctrl-w") == EditBuffer("one ", 4)
    assert EditBuffer("   ", 3).key("ctrl-w") == EditBuffer("   ", 3)  # nothing to remove
    assert EditBuffer("one two", 4).key("ctrl-w") == EditBuffer("two", 0)


# --- the caret and the ellipsis -----------------------------------------------------


def _reversed_text(line: Text) -> str:
    """The characters of ``line`` drawn with the caret's reverse attribute."""
    return "".join(
        line.plain[span.start : span.end]
        for span in line.spans
        if span.style and "reverse" in str(span.style)
    )


@pytest.mark.parametrize(("inner", "cursor"), [(2, 0), (3, 3), (3, 2), (4, 4), (5, 4), (6, 2)])
def test_the_caret_never_spreads_onto_the_ellipsis(inner: int, cursor: int) -> None:
    line = text_line(DEFAULT, inner, "abcdefghij", cursor, focused=True)

    assert line.cell_len == inner
    assert "\u2026" in line.plain  # the text is cut
    assert "\u2026" not in _reversed_text(line)
    assert len(_reversed_text(line)) == 1  # the caret is one character


@pytest.mark.parametrize("cursor", [10, 9, 8, 7, 5])
def test_moving_the_caret_left_from_the_end_does_not_slide_the_text(cursor: int) -> None:
    text = "abcdefghij"
    line = text_line(DEFAULT, 6, text, cursor, focused=True)
    at_end = text_line(DEFAULT, 6, text, len(text), focused=True)

    assert line.plain == at_end.plain  # the view holds still while the caret stays in it
    assert _reversed_text(line) == (text[cursor] if cursor < len(text) else " ")


def test_the_caret_is_always_visible_and_the_row_is_exactly_as_wide() -> None:
    text = "abcdefghijklmnopqrstuvwxyz"
    for inner in (1, 2, 3, 5, 8, 20):
        for cursor in range(len(text) + 1):
            line = text_line(DEFAULT, inner, text, cursor, focused=True)
            assert line.cell_len == inner
            if inner >= 3:
                assert len(_reversed_text(line)) == 1, (inner, cursor, line.plain)


def test_wide_characters_scroll_by_cells_not_characters() -> None:
    text = "\u65e5\u672c\u8a9e\u30c6\u30b9\u30c8" * 3  # 18 characters, 36 cells
    for inner in (9, 12, 15):
        for cursor in (0, 5, 9, 17, 18):
            line = text_line(DEFAULT, inner, text, cursor, focused=True)
            assert line.cell_len == inner, (inner, cursor)
            assert _reversed_text(line)  # the caret shows
    at_end = text_line(DEFAULT, 9, text, len(text), focused=True)
    assert at_end.plain == text[-4:] + " "  # four 2-cell characters and the caret cell
    assert _reversed_text(at_end) == " "


# --- completing paths ---------------------------------------------------------------


class _Entry:
    def __init__(self, name: str, *, directory: bool | OSError) -> None:
        self.name = name
        self._directory = directory

    def is_dir(self) -> bool:
        if isinstance(self._directory, OSError):
            raise self._directory
        return self._directory


class _Listing:
    """What ``os.scandir`` returns, over ``entries``, counting how many were pulled."""

    def __init__(self, entries: Iterator[_Entry]) -> None:
        self._entries = entries
        self.pulled = 0

    def __enter__(self) -> _Listing:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def __iter__(self) -> Iterator[_Entry]:
        for entry in self._entries:
            self.pulled += 1
            yield entry


def test_completion_puts_directories_first_whatever_order_the_filesystem_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("b_dir", "d_dir"):
        (tmp_path / name).mkdir()
    for name in ("a_file", "c_file"):
        (tmp_path / name).write_text("x")
    real = os.scandir
    expected = [f"{tmp_path}/{name}" for name in ("b_dir/", "d_dir/", "a_file", "c_file")]

    for reverse in (False, True):

        def listing(path: str, *, reverse: bool = reverse) -> _Listing:
            with real(path) as entries:
                found = sorted(entries, key=lambda entry: entry.name, reverse=reverse)
            return _Listing(iter(found))  # type: ignore[arg-type]

        monkeypatch.setattr(os, "scandir", listing)
        assert list(complete_paths(f"{tmp_path}/")) == expected


def test_completion_stops_scanning_a_huge_directory_and_still_caps_its_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = _Listing(_Entry(f"item{n:05d}", directory=False) for n in range(5 * MAX_SCANNED))
    monkeypatch.setattr(os, "scandir", lambda path: listing)

    found = complete_paths("/some/dir/item")

    assert len(found) == MAX_CANDIDATES
    assert listing.pulled <= MAX_SCANNED + 1  # it never walked the other four fifths


def test_one_entry_that_cannot_be_inspected_does_not_hide_the_others(tmp_path: Path) -> None:
    (tmp_path / "loop").symlink_to("loop")  # is_dir() raises "too many levels of symbolic links"
    (tmp_path / "real").mkdir()
    (tmp_path / "file").write_text("x")

    assert complete_paths(f"{tmp_path}/") == (
        f"{tmp_path}/real/",
        f"{tmp_path}/file",
        f"{tmp_path}/loop",
    )


def test_an_entry_whose_inspection_fails_is_offered_as_a_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = _Listing(
        iter([_Entry("a", directory=PermissionError("no")), _Entry("b", directory=True)])
    )
    monkeypatch.setattr(os, "scandir", lambda path: listing)

    assert complete_paths("/x/") == ("/x/b/", "/x/a")


def test_option_row_draws_the_marked_positions_bold_and_underlined() -> None:
    row = option_row(
        DEFAULT, 20, label="acme/api", label_style=Style(color="white"), marks={0, 1, 5, 6, 7}
    )

    marked = [row.plain[span.start : span.end] for span in row.spans if span.style == _MATCH]
    assert marked == ["ac", "api"]  # neighbouring positions are one run
    assert row.cell_len == 20


def test_a_theme_restyles_what_a_search_matched() -> None:
    frame = _themed(**{"screen.match": "italic"})
    row = option_row(frame, 20, label="acme", label_style=Style.null(), marks={0})

    assert [row.plain[s.start : s.end] for s in row.spans if s.style == Style(italic=True)] == ["a"]
    assert not [span for span in row.spans if span.style == _MATCH]


def test_marks_beyond_the_label_or_cut_off_by_the_ellipsis_style_nothing_else() -> None:
    row = option_row(
        DEFAULT,
        12,
        label="acme/api-gateway",
        label_style=Style.null(),
        trail="detail",
        marks={2, 40},
    )

    assert [row.plain[s.start : s.end] for s in row.spans if s.style == _MATCH] == ["m"]
    assert row.cell_len == 12
    short = option_row(DEFAULT, 5, label="acme/api-gateway", label_style=Style.null(), marks={10})
    assert short.cell_len == 5
    assert not [span for span in short.spans if span.style == _MATCH]


def test_a_note_counts_the_lines_rich_wraps_it_to() -> None:
    assert note_lines("", 10) == 0
    assert note_lines("xxxxxxxxxx y", 10) == 2  # a word that fills the line pushes the next down
    assert note_lines("a\nb", 10) == 2
    assert note_lines("enter edit · delete remove · m move · done or ctrl-s writes", 58) == 2
