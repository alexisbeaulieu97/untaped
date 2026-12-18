"""Numbers a YAML file spelled out, so a text input keeps the file's spelling.

YAML reads ``3.10`` as the number 3.1 and ``0755`` as 493; a text input given
either would read ``3.1`` or ``493``. :func:`read_spelled` loads a values file
so each number also carries the text it was written as: a text input takes
that text, any other input the number. :func:`plain` turns them back into
plain numbers, so what a consumer receives dumps like any other value.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


class _SpelledInt(int):
    """An int, and the text a file wrote it as."""

    spelling: str = ""


class _SpelledFloat(float):
    """A float, and the text a file wrote it as."""

    spelling: str = ""


def spelling(value: object) -> str | None:
    """The text a file wrote ``value`` as, or ``None`` when it was not a spelled number."""
    if isinstance(value, _SpelledInt | _SpelledFloat):
        return value.spelling
    return None


def plain(value: object) -> object:
    """``value`` with every spelled number turned back into a plain one."""
    if isinstance(value, _SpelledInt):
        return int(value)
    if isinstance(value, _SpelledFloat):
        return float(value)
    if isinstance(value, list):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    return value


def read_spelled(path: Path, *, flag: str) -> dict[str, Any]:
    """The mapping ``path`` holds (as the SDK reads it), its YAML numbers spelled.

    The SDK's reader checks the file and says what is wrong with it; a JSON
    file keeps its numbers plain, as JSON spells a text value in quotes.
    """
    from untaped.sdk.storage import read_structured_file  # noqa: PLC0415 - only when read

    data = read_structured_file(path, flag=flag)
    if not data or path.suffix.lower() == ".json":
        return data
    loaded = yaml.load(path.expanduser().read_text(encoding="utf-8"), Loader=_SpellingLoader)
    return loaded if isinstance(loaded, dict) else data


class _SpellingLoader(yaml.SafeLoader):
    """The safe loader, whose ints and floats keep their source text."""


def _spelled_int(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> _SpelledInt:
    value = _SpelledInt(loader.construct_yaml_int(node))
    value.spelling = node.value
    return value


def _spelled_float(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> _SpelledFloat:
    value = _SpelledFloat(loader.construct_yaml_float(node))
    value.spelling = node.value
    return value


_SpellingLoader.add_constructor("tag:yaml.org,2002:int", _spelled_int)
_SpellingLoader.add_constructor("tag:yaml.org,2002:float", _spelled_float)
