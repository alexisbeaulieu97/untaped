"""The ``Vars`` block: files in order, then ``--var`` pairs over them."""

from __future__ import annotations

from pathlib import Path

from untaped_values.api import Input, Vars, resolve


def test_values_read_the_files_in_order_then_the_pairs(tmp_path: Path) -> None:
    first = tmp_path / "first.yml"
    first.write_text("a: 1\nb: 1\nc: 1\n")
    second = tmp_path / "second.yml"
    second.write_text("b: 2\nc: 2\n")

    block = Vars(var=[("c", "3")], vars_file=[first, second])

    assert block.values() == {"a": 1, "b": 2, "c": "3"}


def test_a_text_input_keeps_the_spelling_a_vars_file_gives(tmp_path: Path) -> None:
    given = tmp_path / "vars.yml"
    given.write_text("python: 3.10\nmode: 0755\nsizes: [1.50, 2]\nratio: 3.10\ncount: 0755\n")
    specs = {
        "python": Input(type="str"),
        "mode": Input(type="str"),
        "sizes": Input(type="list", items="str"),
        "ratio": Input(type="float"),
        "count": Input(type="int"),
    }

    values = resolve(specs, [Vars(vars_file=[given]).values()]).values

    assert values == {
        "python": "3.10",
        "mode": "0755",
        "sizes": ["1.50", "2"],
        "ratio": 3.1,
        "count": 493,
    }
    # What a number input gets is a plain number, so any consumer can dump it.
    assert type(values["ratio"]) is float
    assert type(values["count"]) is int
