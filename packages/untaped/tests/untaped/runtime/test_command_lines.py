"""The reader of a quoted ``untaped`` command line: the argv its command parses."""

from __future__ import annotations

import pytest

from untaped.runtime.command_lines import argv_of


@pytest.mark.parametrize(
    "line",
    [
        "untaped -C repo lint docs",
        "untaped -C=repo lint docs",
        "untaped lint -C=repo docs",
        "untaped --profile work lint docs",
        "untaped --profile=work lint docs",
        "untaped -C=repo --profile=work,ci --verbose lint docs",
    ],
)
def test_a_global_option_is_left_out_with_its_value_however_it_is_joined(line: str) -> None:
    argv, placeholders = argv_of(line)

    assert argv == ["lint", "docs"]
    assert placeholders == set()
