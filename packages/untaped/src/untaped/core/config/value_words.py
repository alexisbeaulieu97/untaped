"""What is wrong with a value a setting refused, and how to write it, in plain words.

A refused value reaches the user as ``invalid value for KEY: …`` from
``config set``, a plugin's plan and the setup screen alike. Pydantic's own
sentence (``Input should be a valid URL, relative URL without a base``) says
which rule failed, not what to type: :func:`plain_issue` says the second for
the mistakes a person makes at a prompt, a URL without its scheme, a word
that is no boolean or number, a list or a map not written as JSON, and
leaves every other issue as its validator worded it.

A suggested spelling is only printed when the setting's own type accepts it,
and a value that may hold a secret is never repeated.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from typing import Any

import yaml
from pydantic import TypeAdapter, ValidationError

from untaped.sdk._keys import ENTRY_NAME, map_value_type
from untaped.sdk._schema import FieldDescriptor
from untaped.sdk.errors import validation_issue
from untaped.sdk.words import q


def plain_issue(key: str, descriptor: FieldDescriptor, error: Mapping[str, Any]) -> str:
    """One validation ``error`` of a value given for ``key``, as ``[where: ]what to write``.

    ``error`` is an item of a ``ValidationError``'s ``errors()``. Its
    location is left out when it is ``key`` itself, so the message names the
    key once; an item of a list or a field of a map keeps its own.
    """
    at_key = tuple(str(part) for part in error.get("loc", ())) in ((), descriptor.path)
    words = _words(key, descriptor, error, at_key=at_key)
    issue = validation_issue({**error, "msg": words})
    _, dot, leaf = key.rpartition(".")
    for loc in (key, leaf if dot else None):
        if loc is not None and issue.startswith(f"{loc}: "):
            return issue.removeprefix(f"{loc}: ")
    return issue


def _words(key: str, descriptor: FieldDescriptor, error: Mapping[str, Any], *, at_key: bool) -> str:
    kind = error.get("type")
    message = str(error.get("msg", "invalid value"))
    given = error.get("input")
    # A secret is never repeated, nor a value that isn't the text someone typed.
    shown = q(given) if isinstance(given, str) and not descriptor.holds_secret else None
    if kind in ("url_parsing", "url_scheme") and isinstance(given, str):
        return _url_words(error, given, shown)
    if kind == "bool_parsing":
        return _instead("write true or false", shown)
    if kind == "int_parsing":
        return _instead("write a whole number", shown)
    if kind == "float_parsing":
        return _instead("write a number", shown)
    if at_key and kind == "list_type":
        return f"a list is written as JSON, for example {_list_example(descriptor, given)}"
    if at_key and kind == "dict_type":
        example, name = _map_example(descriptor, given)
        return (
            f"a map is written as JSON, for example {example}, "
            f"or one entry by its own key ({key}.{name})"
        )
    if at_key and kind == "model_type":
        names = list(getattr(descriptor.annotation, "model_fields", ()))
        if names:
            return (
                f"it holds {_and(names)}: write them as JSON, "
                f"or one by its own key ({key}.{names[0]})"
            )
    return message.replace("Input should be ", "must be ", 1)


def _instead(write: str, shown: str | None) -> str:
    return write if shown is None else f"{write}, not {shown}"


def _url_words(error: Mapping[str, Any], given: str, shown: str | None) -> str:
    if "://" in given:
        if error.get("type") == "url_scheme":
            return "the scheme must be http or https"
        detail = (error.get("ctx") or {}).get("error")
        return f"not a valid URL: {detail}" if detail else "not a valid URL"
    if not given.strip():
        return "a URL starts with its scheme, for example https://example.com"
    if shown is None or "@" in given:
        # What stands before an @ may be a password.
        return "the URL has no scheme; write it with https:// in front"
    return f"{shown} has no scheme; write https://{given.strip().lstrip('/')}"


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _accepted(descriptor: FieldDescriptor, value: object) -> bool:
    """Whether the setting's own type takes ``value``: an example it refuses helps nobody."""
    try:
        TypeAdapter(descriptor.annotation).validate_python(value)
    except ValidationError:
        return False
    return True


def _scalar(text: str) -> object:
    """``text`` as YAML reads one word: ``80`` a number, ``acme`` itself."""
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    return text if isinstance(value, dict | list) or value is None else value


def _json(value: object) -> str:
    return shlex.quote(json.dumps(value, ensure_ascii=False))


def _list_example(descriptor: FieldDescriptor, given: object) -> str:
    """The list ``given`` most likely meant (``acme, globex``), else one of the item type."""
    if not descriptor.holds_secret and isinstance(given, str | int | float):
        items = [_scalar(part.strip()) for part in str(given).split(",") if part.strip()]
        if items and _accepted(descriptor, items):
            return _json(items)
    for example in (["acme", "globex"], [1, 2]):
        if _accepted(descriptor, example):
            return _json(example)
    return _json(["acme", "globex"])


def _map_example(descriptor: FieldDescriptor, given: object) -> tuple[str, str]:
    """The map ``given`` most likely meant (``name=value``) and its entry's name, else a pattern."""
    if not descriptor.holds_secret and isinstance(given, str) and "=" in given:
        name, _, value = given.partition("=")
        example = {name.strip(): _scalar(value.strip())}
        if ENTRY_NAME.fullmatch(name.strip()) and _accepted(descriptor, example):
            return _json(example), name.strip()
    if map_value_type(descriptor.annotation) is str:
        return _json({"NAME": "VALUE"}), "NAME"
    return shlex.quote('{"NAME": VALUE}'), "NAME"
