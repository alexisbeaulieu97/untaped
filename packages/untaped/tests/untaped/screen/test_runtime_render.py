"""How a runtime frame is drawn: literal text, no highlighter, a pinned footer."""

from __future__ import annotations

from typing import Any

import pytest
from rich.text import Text

from core_test_support.screen.support import Probe, make_screen
from untaped.runtime.theme import BUILTIN_THEMES
from untaped.screen.core import SHARED_KEYS, Binding, Frame, KeyPress, Resize, Screen
from untaped.screen.runtime import Runtime, SyncHost, capture_console
from untaped.sdk._theme import ThemeSpec
from untaped.sdk.testing.screens import rendered_text


def _screen(view_text: str, *, layout: str = "full") -> Screen[Any, Any]:
    return make_screen(view=lambda model, frame: view_text, layout=layout)


def _runtime(screen: Screen[Any, Any], size: tuple[int, int] = (40, 8)) -> Runtime[Any, Any]:
    runtime = Runtime(screen, SyncHost(), theme=BUILTIN_THEMES["default"], size=size)
    runtime.start()
    return runtime


@pytest.mark.parametrize("text", ["[WIP] fix [/]", ":smile:", "[bold]x"])
def test_a_view_string_is_literal_text(text: str) -> None:
    runtime = _runtime(_screen(text))
    assert rendered_text(runtime.renderable(), 40, 8).splitlines()[0] == text


def test_the_highlighter_is_off() -> None:
    runtime = _runtime(_screen("count 42 and True"))
    console = capture_console(40, 8, color_system="truecolor", no_color=False)
    console.print(runtime.renderable(), end="")
    first_line = console.file.getvalue().split("\n")[0]  # type: ignore[attr-defined]
    assert "42" in first_line
    assert "\x1b" not in first_line


def test_a_text_view_keeps_its_own_style() -> None:
    screen = make_screen(view=lambda model, frame: Text("styled", style="bold"))
    console = capture_console(40, 8, color_system="truecolor", no_color=False)
    console.print(_runtime(screen).renderable(), end="")
    assert "\x1b[1mstyled" in console.file.getvalue()  # type: ignore[attr-defined]


def test_footer_is_pinned_to_the_last_row() -> None:
    lines = rendered_text(_runtime(_screen("top")).renderable(), 40, 8).splitlines()
    assert len(lines) == 8
    assert lines[0] == "top"
    assert lines[-1] == "esc back · ? help"
    assert all(line == "" for line in lines[1:-1])


def test_the_view_is_given_the_rows_above_the_footer() -> None:
    seen: list[Frame] = []

    def view(model: int, frame: Frame) -> str:
        seen.append(frame)
        return "x"

    _runtime(make_screen(view=view), (50, 10)).renderable()
    assert (seen[-1].width, seen[-1].height) == (50, 9)
    assert seen[-1].theme is BUILTIN_THEMES["default"]


def test_an_inline_screen_has_no_fixed_height() -> None:
    lines = rendered_text(_runtime(_screen("one line", layout="inline")).renderable(), 40, 8)
    assert lines.splitlines() == ["one line", "esc back · ? help"]


def test_a_long_footer_is_cut_with_the_ellipsis() -> None:
    probe = Probe()
    runtime = Runtime(probe.screen, SyncHost(), theme=BUILTIN_THEMES["default"], size=(10, 4))
    runtime.start()
    last = rendered_text(runtime.renderable(), 10, 4).splitlines()[-1]
    assert last == "esc back …"


def test_the_help_overlay_follows_the_themes_border() -> None:
    plain = Runtime(_screen("x"), SyncHost(), theme=BUILTIN_THEMES["plain"], size=(40, 14))
    plain.start()
    plain.send(KeyPress("?"))
    text = rendered_text(plain.renderable(), 40, 14)
    assert "+-" in text
    assert text.isascii()


def test_the_help_overlay_without_a_border_draws_no_box() -> None:
    theme = ThemeSpec(border="none")
    runtime = Runtime(_screen("x"), SyncHost(), theme=theme, size=(40, 14))
    runtime.start()
    runtime.send(KeyPress("?"))
    text = rendered_text(runtime.renderable(), 40, 14)
    assert not any(char in text for char in "+|─│╭╮╰╯┌┐└┘")
    assert "esc" in text
    assert "esc closes help" in text


def test_the_help_overlay_names_the_space_bar() -> None:
    screen = make_screen(keys=(Binding(" ", "toggle", object()),))
    runtime = Runtime(screen, SyncHost(), theme=BUILTIN_THEMES["default"], size=(40, 14))
    runtime.start()
    runtime.send(KeyPress("?"))
    lines = rendered_text(runtime.renderable(), 40, 14).splitlines()
    # The pinned footer (the last line) also says "space toggle"; look at the overlay only.
    overlay = lines[:-1]
    assert any("│ space" in line and "toggle" in line for line in overlay)


def test_capture_console_needs_its_colour_choices_spelled_out() -> None:
    with pytest.raises(TypeError):
        capture_console(10, 2)  # type: ignore[call-arg]


# --- a help overlay taller than the terminal -----------------------------------------

_KEYS = (
    Binding(" ", "on/off", object()),
    Binding("p", "policy", object()),
    Binding("e", "edit input", object()),
)


def _help(size: tuple[int, int], *keys: str, theme: ThemeSpec | None = None) -> list[str]:
    """The overlay's lines (the footer left out) after opening help and pressing ``keys``."""
    screen = make_screen(keys=_KEYS, shared_labels={"ctrl-s": "save"})
    runtime = Runtime(screen, SyncHost(), theme=theme or BUILTIN_THEMES["default"], size=size)
    runtime.start()
    for key in ("?", *keys):
        runtime.send(KeyPress(key))
    lines = rendered_text(runtime.renderable(), *size).splitlines()[:-1]
    return [line.strip() for line in lines if line.strip()]


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip("│").split("│")]


def test_a_help_overlay_that_fits_shows_every_key_and_no_marker() -> None:
    lines = _help((40, 24))

    assert len(lines) == 10 + 4  # three bindings and seven shared keys in the box
    assert not any("more" in line for line in lines)


def test_a_help_overlay_taller_than_the_terminal_keeps_its_box_and_says_what_is_below() -> None:
    lines = _help((40, 10))

    assert lines[0] == "Keys"
    assert lines[-1] == "esc closes help"
    assert len(lines) == 9  # the nine lines above the footer, the box whole
    assert [_cells(line) for line in lines[2:-2]] == [
        ["space", "on/off"],
        ["p", "policy"],
        ["e", "edit input"],
        ["esc", "back"],
        ["down", "… 6 more"],
    ]


def test_down_scrolls_the_help_overlay_and_up_scrolls_it_back() -> None:
    once = _help((40, 10), "down")
    back = _help((40, 10), "down", "down", "up", "up", "up")

    assert [_cells(line) for line in once[2:-2]] == [
        ["up", "… 2 more"],
        ["e", "edit input"],
        ["esc", "back"],
        ["ctrl-c", "quit"],
        ["down", "… 5 more"],
    ]
    assert back == _help((40, 10))


def test_every_key_of_a_long_help_overlay_can_be_reached() -> None:
    seen: set[str] = set()
    for presses in range(8):
        lines = _help((40, 10), *["down"] * presses)
        seen.update(_cells(line)[0] for line in lines[2:-2] if "more" not in line)

    assert seen == {"space", "p", "e", *SHARED_KEYS}
    assert _help((40, 10), *["down"] * 30) == _help((40, 10), "end")  # it stops at the end
    assert [_cells(line) for line in _help((40, 10), "end")[2:-2]] == [
        ["up", "… 6 more"],
        ["shift-tab", "previous field"],
        ["enter", "activate"],
        ["ctrl-s", "save"],
        ["?", "help"],
    ]


def test_a_scrolled_help_overlay_keeps_its_width() -> None:
    borders = {_help((40, 10), *["down"] * presses)[1] for presses in range(6)}

    assert len(borders) == 1  # as wide as its widest key and label, wherever it is


def test_the_page_keys_and_home_scroll_the_help_overlay() -> None:
    paged = _help((40, 10), "pagedown")

    assert _cells(paged[2]) == ["up", "… 4 more"]
    assert _cells(paged[3]) == ["ctrl-c", "quit"]
    assert _help((40, 10), "pagedown", "pageup") == _help((40, 10))
    assert _help((40, 10), "end", "home") == _help((40, 10))


def test_a_help_overlay_opens_at_the_top_again() -> None:
    assert _help((40, 10), "end", "esc", "?") == _help((40, 10))


def test_a_scrolled_help_overlay_follows_a_resize() -> None:
    screen = make_screen(keys=_KEYS)
    runtime = Runtime(screen, SyncHost(), theme=BUILTIN_THEMES["default"], size=(40, 10))
    runtime.start()
    for key in ("?", "end"):
        runtime.send(KeyPress(key))
    runtime.send(Resize(40, 30))

    text = rendered_text(runtime.renderable(), 40, 30)

    assert "space" in text and "more" not in text


def test_a_long_help_overlay_without_a_border_scrolls_too() -> None:
    lines = _help((40, 10), theme=ThemeSpec(border="none"))

    assert lines[0] == "Keys" and lines[-1] == "esc closes help"
    assert len(lines) == 9
    assert lines[-2].split() == ["down", "…", "4", "more"]


def test_a_long_help_overlay_uses_the_themes_ellipsis() -> None:
    lines = _help((40, 10), theme=BUILTIN_THEMES["plain"])

    assert "... 6 more" in lines[-3]
    assert "\n".join(lines).isascii()


def test_a_terminal_too_short_for_markers_still_scrolls_the_help_overlay() -> None:
    top = _help((40, 7))
    down = _help((40, 7), "down")

    assert [_cells(line)[0] for line in top[2:-2]] == ["space", "p"]
    assert [_cells(line)[0] for line in down[2:-2]] == ["p", "e"]
