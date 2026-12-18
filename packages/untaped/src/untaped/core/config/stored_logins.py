"""The stored credentials a settings write leaves behind, and what to say about them.

A stored credential answers the exact key it was filed for: the server's
URL and how its certificate is checked. Changing one of those after a login
is two valid steps in an order that strands the login, and the next command
then finds no credential. The write that does it says so at once, with the
command that files one for the new settings. Nothing is moved: a secret
stored for one server is never sent to another because a setting changed.

A write to the base reaches further than its own profile: every other
profile reads the base beneath its own values, so one that inherits the
changed field has a new key too (:func:`answers_elsewhere`,
:func:`left_behind_elsewhere`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from untaped.runtime.config_file import read_config_dict
from untaped.runtime.profile_resolver import DEFAULT_PROFILE
from untaped.runtime.run import child_run
from untaped.runtime.settings import active_settings_layout, load_settings_section
from untaped.sdk.errors import ConfigError
from untaped.sdk.network.credentials import (
    SHORT_ID,
    credential_key,
    declared_credentials,
    describe_key,
)
from untaped.sdk.words import run_hint

if TYPE_CHECKING:
    from untaped.core.config.use_cases import Note

type Answers = dict[str, tuple[str, str | None, bool]]
"""Per credential name: its key as messages show it, the stored row answering it (its short
id), and whether anything answers it at all."""


def answers(section: str, profile: str) -> Answers:
    """What answers each credential of ``section`` as ``profile`` defines its key now.

    Empty for a section with no credential, or settings that do not validate
    (the write's own error, or doctor, says why).
    """
    declared = declared_credentials(section)
    if not declared:
        return {}
    found: Answers = {}
    with child_run(profiles=profile, folder=False):
        try:
            settings = load_settings_section(section)
        except ConfigError:
            return {}
        for credential in declared:
            key = credential_key(credential, settings)
            if key is None:
                continue
            answer = credential.answer(key)
            stored = answer is not None and answer.step == "stored" and answer.row is not None
            row = answer.row[:SHORT_ID] if stored and answer and answer.row else None
            found[credential.name] = (describe_key(key), row, answer is not None)
    return found


def left_behind(section: str, profile: str, before: Answers) -> tuple[Note, ...]:
    """A warning for each stored credential that answered ``before`` the write and not after.

    Nothing when something else answers the new key (a variable, another
    stored login): the next command has its credential.
    """
    after = answers(section, profile)
    pick = "" if profile == DEFAULT_PROFILE else f"--profile {profile} "
    logins = {each.name: each.login for each in declared_credentials(section)}
    notes: list[Note] = []
    for name, (was_for, row, _) in before.items():
        now_for, _, answered = after.get(name, (was_for, None, True))
        if row is None or answered:  # the texts may match: a URL's password shows masked
            continue
        noun = name.replace("_", " ")
        notes.append(
            (
                "warning",
                f"the stored {section} {noun} ({row}) is for {was_for}, not for {now_for}: a "
                f"stored {noun} answers only the settings it was stored for; "
                f"{run_hint(pick + logins[name])} to store one for these",
            )
        )
    return tuple(notes)


def answers_elsewhere(section: str, profile: str) -> dict[str, Answers]:
    """:func:`answers` for each profile that reads ``profile`` beneath its own values.

    Only the base is read beneath another profile, so any other ``profile``
    has none. Each is read as a run that picks it alone resolves it.
    """
    if profile != DEFAULT_PROFILE or not declared_credentials(section):
        return {}
    names = active_settings_layout().profile_names(read_config_dict())
    found = {name: answers(section, name) for name in names if name != profile}
    return {name: each for name, each in found.items() if each}


def left_behind_elsewhere(
    section: str, before: Mapping[str, Answers]
) -> dict[str, tuple[Note, ...]]:
    """Per profile of ``before``, :func:`left_behind`'s warnings after a write to another profile.

    Each names its profile, which the write did not: the one written to
    has its own lines. A profile with nothing left behind is left out.
    """
    found: dict[str, tuple[Note, ...]] = {}
    for profile, was in before.items():
        notes = left_behind(section, profile, was)
        if notes:
            found[profile] = tuple((kind, f"in profile {profile}, {text}") for kind, text in notes)
    return found


__all__ = ["Answers", "answers", "answers_elsewhere", "left_behind", "left_behind_elsewhere"]
