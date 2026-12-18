"""Format-convention tests for the render module (ex-test_output.py).

These pin the cross-tool output conventions: json/yaml round-trip, raw
first-key + tab rules, dotted-column resolution, COLUMNS-driven table
width, Rich-markup safety, and the pipe envelope shape.
"""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from rich.cells import cell_len

from untaped.runtime.theme import BUILTIN_THEMES, OutputFormat
from untaped.sdk._ui import Ui, collection, detail
from untaped.sdk.fields import MarkedCell


@pytest.fixture
def rows() -> list[dict[str, object]]:
    return [
        {"id": 1, "name": "alpha", "project_id": 100},
        {"id": 2, "name": "beta", "project_id": 200},
    ]


def _render(rows, **kwargs) -> str:
    return collection(Ui(), rows, **kwargs)


def test_json_format_round_trips(rows: list[dict[str, object]]) -> None:
    out = _render(rows, fmt="json")
    assert json.loads(out) == rows


def test_yaml_format_round_trips(rows: list[dict[str, object]]) -> None:
    out = _render(rows, fmt="yaml")
    assert yaml.safe_load(out) == rows


def test_raw_single_column_one_per_line(rows: list[dict[str, object]]) -> None:
    out = _render(rows, fmt="raw", columns=["name"])
    assert out.splitlines() == ["alpha", "beta"]


def test_raw_multi_column_tab_separated(rows: list[dict[str, object]]) -> None:
    out = _render(rows, fmt="raw", columns=["name", "project_id"])
    assert out.splitlines() == ["alpha\t100", "beta\t200"]


def test_raw_without_columns_picks_first_key(rows: list[dict[str, object]]) -> None:
    out = _render(rows, fmt="raw")
    assert out.splitlines() == ["1", "2"]


def test_table_format_returns_renderable_string(rows: list[dict[str, object]]) -> None:
    out = _render(rows, fmt="table")
    # Each row's name should appear somewhere in the rendered table.
    assert "alpha" in out
    assert "beta" in out


def test_unknown_format_raises() -> None:
    with pytest.raises(ValueError, match="unknown format"):
        _render([], fmt="xml")  # type: ignore[arg-type]


def test_columns_filter_for_json(rows: list[dict[str, object]]) -> None:
    out = _render(rows, fmt="json", columns=["name"])
    assert json.loads(out) == [{"name": "alpha"}, {"name": "beta"}]


def test_output_format_literal_type() -> None:
    # Ensures OutputFormat is exported and usable for type annotation.
    fmt: OutputFormat = "json"
    assert fmt == "json"


@pytest.fixture
def nested_rows() -> list[dict[str, object]]:
    return [
        {
            "id": 1,
            "name": "alpha",
            "details": {
                "project": {"id": 10, "name": "configs"},
                "credentials": [
                    {"id": 30, "name": "ssh"},
                    {"id": 31, "name": "token"},
                ],
            },
        },
        {
            "id": 2,
            "name": "beta",
            # Missing details entirely — must resolve to None, not error.
        },
    ]


def test_dotted_column_resolves_nested_value(
    nested_rows: list[dict[str, object]],
) -> None:
    out = _render(nested_rows, fmt="raw", columns=["name", "details.project.name"])
    assert out.splitlines() == ["alpha\tconfigs", "beta\t"]


def test_dotted_column_in_json_uses_full_dotted_key(
    nested_rows: list[dict[str, object]],
) -> None:
    out = _render(nested_rows, fmt="json", columns=["details.project.name"])
    parsed = json.loads(out)
    assert parsed == [
        {"details.project.name": "configs"},
        {"details.project.name": None},
    ]


def test_dotted_column_resolves_for_table(
    nested_rows: list[dict[str, object]],
) -> None:
    """Table format must resolve dotted paths the same way raw/json/yaml do."""
    out = _render(nested_rows, fmt="table", columns=["name", "details.project.name"])
    # Resolved value present.
    assert "configs" in out
    # Column header is the full dotted path (lock in: not bare "name" twice
    # or just the last segment).
    assert "details.project.name" in out
    # Both rows render — the missing-summary row resolves to None, not error.
    assert "alpha" in out and "beta" in out


def test_scalar_list_renders_comma_separated_for_human_formats() -> None:
    rows = [{"name": "alpha", "credentials": ["ssh", "token"]}]
    raw = _render(rows, fmt="raw", columns=["credentials"])
    table = _render(rows, fmt="table", columns=["credentials"])
    # splitlines() matches the rest of this file — robust to trailing newlines.
    assert raw.splitlines() == ["ssh, token"]
    assert "ssh, token" in table


def test_table_render_width_tracks_columns_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rendered table width follows ``COLUMNS`` instead of a hard-coded value.

    Pins auto-detection: a regression to a fixed ``width=N`` would
    produce identical render widths under both env values and this
    test would fail.
    """
    rows = [{"name": "x" * 200}]

    def render_width(cols: str) -> int:
        monkeypatch.setenv("COLUMNS", cols)
        return max(len(line) for line in _render(rows, fmt="table").splitlines())

    assert render_width("60") <= 60
    assert render_width("240") >= 200


def test_table_render_preserves_bracketed_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Square brackets in user data are not interpreted as Rich markup.

    Regression guard: an Arc deployment named
    ``deploy-web-app-staging-[v2.3.1-test]`` previously rendered
    in the ``--format table`` output as ``deploy-web-app-staging-``
    because Rich parsed ``[v2.3.1-test]`` as a (malformed) markup tag
    and silently stripped it. Cells must be wrapped in ``rich.text.Text``
    (or otherwise have markup disabled) so bracketed user data survives
    rendering verbatim.
    """
    long_name = "deploy-web-app-staging-[v2.3.1-test]"
    monkeypatch.setenv("COLUMNS", "200")
    out = _render([{"name": long_name}], fmt="table")
    assert long_name in out


def test_table_render_uses_detected_terminal_width_when_columns_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``COLUMNS`` is unset, table width follows the detected TTY size.

    Regression guard for the previous default: the Console wrote to a
    ``StringIO`` without an explicit ``width``, so Rich could not inspect
    the real TTY and fell back to its hard-coded 80 columns even in a
    wide terminal. ``shutil.get_terminal_size()`` is the standard way to
    pick up the actual size (or honour ``COLUMNS`` when it is set), so we
    pin that ``shutil`` is consulted rather than Rich's 80-col default.
    """
    monkeypatch.delenv("COLUMNS", raising=False)
    monkeypatch.setattr(
        "shutil.get_terminal_size",
        lambda fallback=(80, 24): os.terminal_size((220, 50)),
    )
    rows = [{"name": "x" * 200}]
    width = max(len(line) for line in _render(rows, fmt="table").splitlines())
    assert width >= 200


@pytest.mark.parametrize("renderer", ["table", "list"])
def test_output_does_not_wrap_when_stdout_is_not_a_terminal(
    monkeypatch: pytest.MonkeyPatch, renderer: str
) -> None:
    """Piped output (no terminal size, no ``COLUMNS``) is never wrapped at 80."""
    monkeypatch.delenv("COLUMNS", raising=False)

    def _no_terminal(*_args: object) -> os.terminal_size:
        raise OSError("not a terminal")

    monkeypatch.setattr("os.get_terminal_size", _no_terminal)
    if renderer == "list":
        monkeypatch.setenv("FORCE_COLOR", "1")  # styled record lines render through Rich
    rows = [{"name": "x" * 300, "description": "y " * 100}]
    theme = BUILTIN_THEMES["default" if renderer == "table" else "quiet"]
    lines = collection(Ui(theme=theme), rows, fmt="table").splitlines()
    assert any("x" * 300 in line for line in lines)
    assert any(("y " * 100).strip() in line for line in lines)


def test_columns_still_bounds_the_width_when_piped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    out = _render([{"name": "x" * 300}], fmt="table")
    assert max(len(line) for line in out.splitlines()) <= 60


def test_nested_list_falls_back_to_repr() -> None:
    """Lists of dicts are not flattened — they're structured data the
    user probably wants to inspect via json/yaml, not collapse."""
    rows = [{"name": "alpha", "items": [{"id": 1}, {"id": 2}]}]
    raw = _render(rows, fmt="raw", columns=["items"])
    assert "id" in raw
    assert "{" in raw  # repr-shaped, not "id, id"


def test_pipe_emits_one_self_describing_envelope_per_line(
    rows: list[dict[str, object]],
) -> None:
    out = _render(rows, fmt="pipe")
    lines = out.splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0]) == {
        "untaped": "1",
        "kind": None,
        "record": {"id": 1, "name": "alpha", "project_id": 100},
    }


def test_pipe_ignores_columns_and_emits_full_record(
    rows: list[dict[str, object]],
) -> None:
    out = _render(rows, fmt="pipe", columns=["name"])
    record = json.loads(out.splitlines()[0])["record"]
    assert record == {"id": 1, "name": "alpha", "project_id": 100}


def test_pipe_empty_rows_is_empty_string() -> None:
    assert _render([], fmt="pipe") == ""


def test_pipe_tags_kind_when_supplied(rows: list[dict[str, object]]) -> None:
    out = _render(rows, fmt="pipe", kind="arc.deployment")
    assert json.loads(out.splitlines()[0])["kind"] == "arc.deployment"


# ---- table cells --------------------------------------------------------------


def _table(rows: list[dict[str, object]], **kwargs: object) -> str:
    return collection(Ui(), rows, fmt="table", **kwargs)  # type: ignore[arg-type]


def test_table_columns_are_the_union_of_every_row() -> None:
    out = _table([{"name": "alpha"}, {"name": "beta", "detail": "boom"}])
    assert "detail" in out
    assert "boom" in out


def test_table_flattens_mappings_instead_of_printing_a_repr() -> None:
    out = _table([{"name": "h", "scope": {"parent": {"kind": "Target", "name": "prod"}}}])
    assert "parent.kind=Target, parent.name=prod" in out
    assert "{" not in out


def test_table_leaves_empty_containers_blank() -> None:
    out = _table([{"name": "a", "scope": {}, "tags": []}])
    assert "{}" not in out
    assert "[]" not in out


def test_table_renders_lists_of_mappings_readably() -> None:
    out = _table([{"name": "a", "items": [{"id": 1}, {"id": 2}]}])
    assert "id=1; id=2" in out


def test_table_collapses_multiline_text_to_one_line() -> None:
    out = _table([{"key": "A-1", "body": "first line\n\nsecond line"}])
    assert "first line second line" in out


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("load", 0.25, "0.25"),
        ("ratio", 0.123456, "0.12"),
        ("duration_s", 102.5, "102.5"),  # a name is no mark: Duration is
        ("commit", "0123456789abcdef0123456789abcdef01234567", "0123456789abcdef"),
    ],
)
def test_table_keeps_two_decimals_and_guesses_nothing_from_names(
    key: str, value: object, expected: str
) -> None:
    out = _table([{key: value}], columns=[key])
    assert expected in out


def test_structured_formats_keep_values_verbatim() -> None:
    rows = [{"duration_s": 42.13497729599476, "scope": {}, "body": "a\nb"}]
    assert json.loads(_render(rows, fmt="json")) == rows


def test_wide_table_cells_end_in_an_ellipsis_instead_of_wrapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    out = _table([{"name": "alpha", "description": "word " * 40}])
    lines = out.splitlines()
    assert len(lines) == 5  # top border, header, rule, one row, bottom border
    assert "…" in out


#: An OSC title change, a colour and a C1 CSI: a value someone else wrote.
_ESCAPES = "a\x1b]0;title\x07\x1b[31mred\x9b2J"


@pytest.mark.parametrize("view", ["table", "list"])
def test_human_views_show_control_characters_escaped(view: str) -> None:
    theme = BUILTIN_THEMES["default"].model_copy(update={"collection_view": view})
    out = collection(Ui(theme=theme), [{"name": _ESCAPES}], fmt="table")
    assert "\x1b" not in out and "\x07" not in out and "\x9b" not in out
    assert "a\\x1b]0;title\\x07\\x1b[31mred\\x9b2J" in out


def test_detail_view_shows_control_characters_escaped() -> None:
    out = detail(Ui(), {"summary": _ESCAPES, "body": "line\r\nnext"}, fmt="table")
    assert "\x1b" not in out and "\r" not in out
    assert "summary: a\\x1b]0;" in out


def test_structured_and_raw_formats_keep_control_characters() -> None:
    rows = [{"name": _ESCAPES}]
    assert json.loads(_render(rows, fmt="json")) == rows
    assert _render(rows, fmt="raw") == _ESCAPES


def test_table_header_is_not_rich_markup() -> None:
    out = _table([{"[bold]x": 1}])
    assert "[bold]x" in out


def test_a_roled_cell_is_drawn_in_its_role_and_a_plain_status_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    rows = [
        {"name": "a", "status": MarkedCell("failed", "error")},
        {"name": "b", "status": MarkedCell("successful", "success")},
        {"name": "c", "status": "failed"},  # a column's name is no Status
    ]
    out = _table(rows)
    assert "\x1b[31mfailed" in out
    assert "\x1b[32msuccessful" in out
    assert "\x1b[31ma" not in out
    assert out.count("\x1b[31m") == 1


def test_detail_view_flattens_nested_values() -> None:
    out = detail(Ui(), {"name": "r", "inputs": [{"name": "a"}, {"name": "b"}]}, fmt="table")
    assert "inputs: name=a; name=b" in out


def test_detail_column_wraps_instead_of_being_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    out = _table([{"name": "alpha", "detail": "word " * 20 + "tail"}])
    assert "tail" in out
    assert "…" not in out


@pytest.mark.parametrize("fmt", ["json", "yaml", "raw", "pipe"])
def test_datetimes_in_plain_rows_render_as_utc_timestamps(fmt: OutputFormat) -> None:
    stamp = datetime(2026, 1, 2, 4, 4, 5, 123456, tzinfo=timezone(timedelta(hours=1)))
    out = _render([{"created_at": stamp}], fmt=fmt)
    assert "2026-01-02T03:04:05.123456Z" in out


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 1, 2, 4, 4, 5, 123456, tzinfo=timezone(timedelta(hours=1))),
        "2026-01-02T03:04:05.123456Z",  # a row its command dumped before emitting it
    ],
)
def test_tables_show_timestamps_to_the_second(value: object) -> None:
    row = {"created_at": value, "events": [{"at": "2026-01-02T03:04:05.5Z"}]}

    for out in (_render([row], fmt="table"), detail(Ui(), row, fmt="table")):
        assert "2026-01-02T03:04:05Z" in out
        assert ".1" not in out
        assert ".5" not in out


def test_fitting_narrows_the_widest_column_before_names_and_short_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    rows = [
        {
            "name": "deploy-production-webservers",
            "action": "updated",
            "url": "https://example.com/" + "x" * 100,
        }
    ]
    out = _table(rows)
    assert "deploy-production-webservers" in out
    assert "updated" in out
    assert "https://example.c…xxx" in out  # one word: cut in its middle
    assert max(len(line) for line in out.splitlines()) <= 80


def test_fitting_keeps_every_column_visible_when_the_terminal_is_narrow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "50")
    row = {"name": "n" * 30, "kind": "k" * 20, "scope": "s" * 20, "action": "a" * 20}
    header = _table([row]).splitlines()[1]
    assert all(col in header for col in row)


def test_detail_table_view_flattens_each_field() -> None:
    theme = BUILTIN_THEMES["default"].model_copy(update={"detail_view": "table"})
    out = detail(Ui(theme=theme), {"duration_s": 102.5, "scope": {}}, fmt="table")
    assert "102.5" in out
    assert "{}" not in out


def test_a_status_role_set_to_empty_turns_its_color_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    theme = BUILTIN_THEMES["default"].model_copy(update={"color_roles": {"error": ""}})
    out = collection(Ui(theme=theme), [{"status": MarkedCell("failed", "error")}], fmt="table")
    assert "\x1b[31m" not in out


def test_detail_table_view_draws_a_roled_field_in_its_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    theme = BUILTIN_THEMES["default"].model_copy(update={"detail_view": "table"})
    out = detail(
        Ui(theme=theme), {"name": "a", "status": MarkedCell("failed", "error")}, fmt="table"
    )
    assert "\x1b[31mfailed" in out
    assert "\x1b[31ma" not in out


def test_a_plain_field_value_table_is_not_colored_as_a_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    out = _table([{"field": "status", "value": "failed"}])
    assert "\x1b[31mfailed" not in out


@pytest.mark.parametrize("name", sorted(BUILTIN_THEMES))
@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize("view", ["table", "list"])
def test_screen_tokens_do_not_change_tables(name: str, tty: bool, view: str) -> None:
    """Screen roles and symbols are invisible to tables and detail views."""
    import io

    from untaped.sdk.testing import TtyStringIO

    full = BUILTIN_THEMES[name].model_copy(
        update={"collection_view": view, "detail_view": view}  # type: ignore[dict-item]
    )
    bare = full.model_copy(
        update={
            "color_roles": {
                key: value
                for key, value in full.color_roles.items()
                if not key.startswith("screen.")
            },
            "symbols": {key: full.symbols[key] for key in ("success", "warning", "error", "info")},
        }
    )
    records = [{"id": 1, "name": "alpha"}, {"id": 2, "name": "beta"}]

    def render(theme: object) -> tuple[str, str]:
        stdout = TtyStringIO() if tty else io.StringIO()
        ui = Ui(stdout=stdout, theme=theme)  # type: ignore[arg-type]
        return collection(ui, records, fmt="table"), detail(ui, records[0], fmt="table")

    assert render(full) == render(bare)


def test_a_styled_text_shows_control_characters_escaped_and_keeps_its_styles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rich.text import Text

    from untaped.runtime.render import render_styled

    monkeypatch.delenv("NO_COLOR", raising=False)
    text = Text.assemble(("ok ", "green"), ("a\x1b]52;c;eA==\x1b\\b", "red"), " end")
    out = render_styled(text, colorize=True)
    assert "\x1b]" not in out and "\x1b\\" not in out
    assert "\x1b[32mok \x1b[0m\x1b[31ma\\x1b]52;c;eA==\\x1b\\b\x1b[0m end" in out


def test_headers_and_list_keys_show_control_characters_escaped() -> None:
    row = {"k\x1b]0;x\x07": 1}
    assert "\x1b" not in _table([row])
    assert "k\\x1b]0;x\\x07: 1" in detail(Ui(), row, fmt="table")


def test_a_table_cell_still_collapses_whitespace_controls_to_a_space() -> None:
    assert "a b c" in _table([{"body": "a\rb\x0cc"}])


# ---- which column gives way ---------------------------------------------------


def test_a_wrapped_column_gives_way_before_a_short_one_is_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    row = {
        "rule": "house.no-print",
        "severity": "error",
        "target": "src/app.py",
        "message": "print() writes to stdout; use the logger",
        "location": "src/app.py:2",
    }
    out = _table([row])
    assert "…" not in out
    assert "│ src/app.py │" in out
    assert "│ src/app.py:2 │" in out
    assert len(out.splitlines()) > 5  # the message alone gave way: it wraps
    assert "logger" in out


def test_a_wrapped_column_keeps_its_room_while_a_wide_column_can_be_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    out = _table([{"name": "alpha", "description": "word " * 60, "detail": "why " * 60}])
    header = out.splitlines()[1].split("│")
    assert len(header[3]) - 2 == 30
    assert len(header[2]) - 2 == 15


@pytest.mark.parametrize("width", ["60", "80"])
def test_a_one_word_cell_is_cut_in_its_middle_so_both_ends_show(
    monkeypatch: pytest.MonkeyPatch, width: str
) -> None:
    monkeypatch.setenv("COLUMNS", width)
    root = "/srv/checkouts/" + "long-folder-name/" * 6
    rows = [
        {"path": f"{root}platform-api/.editorconfig", "action": "create"},
        {"path": f"{root}platform-web/.editorconfig", "action": "remove"},
    ]
    out = _table(rows)
    assert "│ /srv/che" in out
    assert "…" in out
    assert "api/.editorconfig │" in out
    assert "web/.editorconfig │" in out
    assert max(len(line) for line in out.splitlines()) <= int(width)
    assert len(out.splitlines()) == 6  # one line a row


def test_a_cell_of_several_words_is_still_cut_at_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    out = _table([{"name": "alpha", "summary": "first words " + "more " * 40 + "last"}])
    assert "first words" in out
    assert "last" not in out


def test_a_cut_cell_counts_wide_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "40")
    out = _table([{"name": "日本語" * 30, "action": "created"}])
    assert "語…日" in out
    assert {cell_len(line) for line in out.splitlines()} == {40}


def test_a_cut_cell_keeps_its_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "40")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    out = _table([{"name": "a", "state": MarkedCell("failed-" * 20, "error")}])
    assert "\x1b[31mfailed-" in out
    assert "…" in out


# ---- booleans -----------------------------------------------------------------


def test_a_table_shows_a_boolean_as_the_config_file_writes_it() -> None:
    row = {"name": "a", "secret": True, "current": False, "flags": [True, False]}
    list_view = Ui(theme=BUILTIN_THEMES["quiet"])
    for out in (
        _table([row]),
        collection(list_view, [row], fmt="table"),
        detail(Ui(), row, fmt="table"),
    ):
        assert "true" in out and "false" in out
        assert "True" not in out and "False" not in out
        assert "true, false" in out


def test_other_formats_keep_a_boolean_as_they_wrote_it() -> None:
    rows: list[dict[str, object]] = [{"name": "a", "secret": True}]
    assert _render(rows, fmt="raw", columns=["name", "secret"]) == "a\tTrue"
    assert json.loads(_render(rows, fmt="json")) == rows
    assert yaml.safe_load(_render(rows, fmt="yaml")) == rows


# ---- whole cells --------------------------------------------------------------


@pytest.mark.parametrize("width", ["60", "80", "110"])
def test_a_whole_cell_wraps_instead_of_being_cut(
    monkeypatch: pytest.MonkeyPatch, width: str
) -> None:
    monkeypatch.setenv("COLUMNS", width)
    command = "untaped config set kite.server.url '<URL>'"
    rows: list[dict[str, object]] = [
        {
            "step": "kite.server",
            "state": "todo",
            "detail": "kite.server is not set in this profile, so nothing can reach the service",
            "run": MarkedCell(command, whole=True),
            "secret": False,
        },
        {"step": "profile", "state": "done", "detail": "profile default exists", "run": ""},
    ]
    out = _table(rows)
    assert "…" not in out
    assert max(len(line) for line in out.splitlines()) <= int(width)
    shown = "".join(line.split("│")[4].strip() for line in out.splitlines()[3:-1])
    assert shown.replace(" ", "") == command.replace(" ", "")


def test_a_whole_cell_is_whole_in_the_first_column_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "50")
    repo = "acme/" + "platform-" * 6 + "dotfiles"
    row = {"repo": MarkedCell(repo, whole=True), "branch": "PROJ-5", "ahead": 0, "behind": 0}
    out = _table([row, {**row, "repo": "acme/docs"}])
    assert "…" not in out
    assert "".join(line.split("│")[1].strip() for line in out.splitlines()[3:-2]) == repo


def test_a_table_narrower_than_its_headers_still_shows_a_whole_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    counts: dict[str, object] = dict.fromkeys(("ahead", "behind", "modified", "untracked"), 0)
    row = {"repo": MarkedCell("acme/dotfiles", whole=True), "branch": "PROJ-5", "state": "ok"}
    blockers = MarkedCell("uncommitted changes", whole=True)
    out = _table([{**row, **counts, "blockers": blockers}])
    cells = [line.split("│")[1:-1] for line in out.splitlines() if "│" in line]
    assert "".join(cell[0].strip() for cell in cells).endswith("acme/dotfiles")
    assert "".join(cell[-1].strip() for cell in cells).endswith("uncommittedchanges")
