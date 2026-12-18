"""``untaped profile …``: list, show, create, rename and delete profiles.

Profile data is stored in the home's ``config.yml``: the base (``default``)
at its top level, named profiles under ``profiles:``. A run stacks the
profiles ``UNTAPED_PROFILE`` and then ``--profile`` name over the base.
"""

from __future__ import annotations

import shlex
from collections.abc import Iterator
from typing import TYPE_CHECKING

from pydantic import Field

from untaped.core.commands.config import Set, Unset
from untaped.core.profile.models import (
    PickedProfile,
    Profile,
    ProfileDeletePreview,
    ProfileOutcome,
    ProfilePick,
    ProfileView,
)
from untaped.core.profile.picking import ways
from untaped.core.profile.project_picks import (
    ProjectPick,
    projects_not_checked,
    projects_picking,
)
from untaped.core.profile.repository import ProfileFileRepository, rewrite_project_picks
from untaped.core.profile.use_cases import (
    CreateProfile,
    CurrentProfile,
    DeleteProfile,
    ListProfiles,
    RenameProfile,
    ShowProfile,
)
from untaped.core.settings import CoreSettings
from untaped.runtime.folder_layer import folder_layer
from untaped.runtime.profile_resolver import (
    ACTIVE_PROFILE_ENV,
    DEFAULT_PROFILE,
    flag_pick,
    folder_picks_aside,
)
from untaped.runtime.settings import get_settings_model, resolve_config_path
from untaped.sdk._confirm import Confirm, DryRun
from untaped.sdk._output import Output
from untaped.sdk._schema import redact_secrets, secret_field_paths
from untaped.sdk.diagnostic import Message
from untaped.sdk.fields import Positional
from untaped.sdk.plugin import Command, Group
from untaped.sdk.words import command_argv, command_line, plural, q

if TYPE_CHECKING:
    from untaped.sdk._run import Diag


class List(Command[CoreSettings]):
    """List the base (default) and every profile, marking the ones the run reads.

    Examples:
        $ untaped profile list
        $ untaped profile list -f json
    """

    output: Output[Profile]

    def run(self) -> Iterator[Profile]:
        for profile in ListProfiles(ProfileFileRepository())():
            yield Profile(name=profile.name, selected=profile.selected, keys=profile.key_count)


class Show(Command[CoreSettings]):
    """Print a profile's settings: the base merged with it, or with the run's pick.

    Secrets show as *** unless --show-secrets is passed, as in config list.
    --raw shows only the keys the profile itself sets.

    Examples:
        $ untaped profile show stage
        $ untaped profile show stage --raw -f json
    """

    name: Positional[str | None] = Field(
        None, description="The profile to show; the run's pick when left out."
    )
    raw: bool = Field(False, description="Show only the keys this profile sets (no merge).")
    show_secrets: bool = Field(False, description="Reveal secret values instead of ***.")
    output: Output[ProfileView] = Output(format="yaml")

    def run(self) -> ProfileView:
        profile = ShowProfile(ProfileFileRepository())(self.name, raw=self.raw)
        data = profile.data
        if not self.show_secrets:
            data = redact_secrets(data, secret_field_paths(get_settings_model()))
        return ProfileView(name=profile.name, selected=profile.selected, raw=self.raw, data=data)


class Current(Command[CoreSettings]):
    """Print the picked profiles, comma-joined: one line for a shell prompt or --profile.

    The pick is the project's profile: (in a project), then UNTAPED_PROFILE's
    profiles, then the root --profile option's; default (the base alone)
    when none names one. In raw and table forms, what picked them (project,
    env, flag, or fallback when nothing picks) goes to stderr; structured
    forms list each profile with its source.

    Examples:
        $ untaped profile current
        $ untaped profile current -f json
    """

    output: Output[ProfilePick] = Output(format="raw")

    def run(self) -> ProfilePick:
        picks = CurrentProfile(ProfileFileRepository())()
        if self.output.format in ("raw", "table"):
            sources = ", ".join(dict.fromkeys(pick.source for pick in picks))
            self.ctx.diag.info(f"(source: {sources or _base_alone()})")
        folder = folder_layer()
        return ProfilePick(
            name=",".join(pick.name for pick in picks) or "default",
            profiles=[PickedProfile(name=pick.name, source=pick.source) for pick in picks],
            folder=str(folder.file) if folder is not None else None,
            skipped=list(folder.skipped) if folder is not None and not folder_picks_aside() else [],
        )


def _base_alone() -> str:
    """What made the run read the base alone, when no profile is picked.

    ``default`` named by ``--profile`` or ``UNTAPED_PROFILE`` is a pick,
    which set the others aside; ``fallback`` is nothing picking at all.
    """
    if flag_pick() == (DEFAULT_PROFILE,):
        return f"flag; --profile {DEFAULT_PROFILE} reads the base alone"
    if folder_picks_aside():
        return f"env; {ACTIVE_PROFILE_ENV}={DEFAULT_PROFILE} reads the base alone"
    return "fallback; nothing picks a profile, so the base alone is read"


class Create(Command[CoreSettings]):
    """Create a profile: empty, or with a copy of another's settings (--copy-from).

    An empty profile reads every setting from the base until it sets its
    own. A copy holds the source's settings as they are now and does not
    follow later changes to them.

    Examples:
        $ untaped profile create stage
        $ untaped profile create lab --copy-from stage --dry-run
    """

    name: Positional[str] = Field(description="The new profile's name.")
    copy_from: str | None = Field(
        None,
        description=(
            "An existing profile (or default) whose settings to copy as they are now; "
            "the copy does not follow later changes to them."
        ),
    )
    dry_run: DryRun
    output: Output[ProfileOutcome]

    def run(self) -> ProfileOutcome:
        left = CreateProfile(ProfileFileRepository())(
            self.name, copy_from=self.copy_from, dry_run=bool(self.dry_run)
        )
        for key in left:
            self.ctx.diag.info(f"left out {key}: only the home's base sets it")
        if not self.dry_run:
            suffix = f" (copied from {self.copy_from})" if self.copy_from else ""
            fill = shlex.join(command_argv(Set.spelled("KEY", "VALUE"), profile=self.name))
            self.ctx.diag.emit(
                Message(
                    level="success",
                    message=f"created profile: {self.name}{suffix}",
                    hint=f"fill it with `{command_line(fill)}`; use it with {ways(self.name)}",
                )
            )
            self._say_what_was_copied()
        return ProfileOutcome(
            name=self.name,
            copied_from=self.copy_from,
            action="planned" if self.dry_run else "created",
        )

    def _say_what_was_copied(self) -> None:
        """One line when the new profile holds copied settings: a copy follows nothing."""
        if self.copy_from is None:
            return
        profiles = ListProfiles(ProfileFileRepository())()
        copied = next((each.key_count for each in profiles if each.name == self.name), 0)
        if not copied:
            return
        own = f"{self.name} has its own copy of {plural(copied, 'setting')}"
        if self.copy_from == DEFAULT_PROFILE:
            them = "it" if copied == 1 else "them"
            self.ctx.diag.info(f"{own} and no longer follows the base for {them}")
        else:
            self.ctx.diag.info(f"{own}: later changes to profile {self.copy_from} do not reach it")


class Delete(Command[CoreSettings]):
    """Delete a profile (the base, default, is not one).

    Projects whose profile: picks it drop it from their .untaped/config.yml;
    the preview lists them. A recorded project that can't be checked (its
    folder is away, or its file can't be read) is named in a warning.

    Examples:
        $ untaped profile delete stage --dry-run
        $ untaped profile delete stage --yes
    """

    name: Positional[str] = Field(description="The profile to delete.")
    confirm: Confirm
    output: Output[ProfileOutcome]

    def run(self) -> ProfileOutcome:
        unset = command_line(Unset.spelled())
        delete = DeleteProfile(ProfileFileRepository(), base_hint=f"remove its keys with `{unset}`")
        preview = delete.preview(self.name)
        projects = projects_picking(self.name)
        if not self.confirm(
            f"Delete profile {q(preview.name)}?", preview=lambda: _lines(preview, projects)
        ):
            return ProfileOutcome(name=self.name, action="planned")
        delete(self.name)
        self.ctx.diag.success(f"deleted profile: {self.name}")
        _report_projects(self.ctx.diag, rewrite_project_picks(projects, self.name, None), projects)
        _warn_not_checked(self.ctx.diag, self.name)
        return ProfileOutcome(name=self.name, action="deleted")


def _lines(preview: ProfileDeletePreview, projects: list[ProjectPick]) -> list[str]:
    return [
        f"config: {resolve_config_path()}",
        f"profile: {preview.name}",
        f"top-level keys: {', '.join(preview.top_level_keys) or '(none)'}",
        *(f"project that picks it: {each.line}" for each in projects),
        *(f"project not checked: {line}" for line in projects_not_checked()),
    ]


def _report_projects(diag: Diag, left: list[ProjectPick], projects: list[ProjectPick]) -> None:
    """One line for the projects whose ``profile:`` was rewritten, and one per project left."""
    done = len(projects) - len(left)
    if done:
        diag.success(f"rewrote profile: in {plural(done, 'project')}")
    for each in left:
        diag.warning(f"profile: not rewritten in {each.line}")


def _warn_not_checked(diag: Diag, profile: str) -> None:
    """One warning per recorded project whose ``profile:`` could not be read.

    It may still pick ``profile`` (a folder moved with ``mv`` does), and a
    run there would then skip the name with a warning that blames the home.
    """
    lines = projects_not_checked()
    for index, line in enumerate(lines, start=1):
        diag.warning(
            f"profile: not checked in {line}",
            hint=(
                f"if it still picks {profile}, edit `profile:` in its .untaped/config.yml"
                if index == len(lines)
                else None
            ),
        )


class Rename(Command[CoreSettings]):
    """Rename a profile, and the name in each project's profile: that picks it.

    A recorded project that can't be checked (its folder is away, or its
    file can't be read) is named in a warning.

    Examples:
        $ untaped profile rename stage staging
        $ untaped profile rename stage staging --dry-run
    """

    old_name: Positional[str] = Field(description="The profile's name now.")
    new_name: Positional[str] = Field(description="Its new name.")
    dry_run: DryRun
    output: Output[ProfileOutcome]

    def run(self) -> ProfileOutcome:
        RenameProfile(ProfileFileRepository())(
            self.old_name, self.new_name, dry_run=bool(self.dry_run)
        )
        projects = projects_picking(self.old_name)
        if self.dry_run:
            for each in projects:
                self.ctx.diag.info(f"would rewrite profile: in {each.line}")
        else:
            self.ctx.diag.success(f"renamed profile: {self.old_name} → {self.new_name}")
            left = rewrite_project_picks(projects, self.old_name, self.new_name)
            _report_projects(self.ctx.diag, left, projects)
        _warn_not_checked(self.ctx.diag, self.old_name)
        return ProfileOutcome(
            name=self.new_name,
            previous_name=self.old_name,
            action="planned" if self.dry_run else "renamed",
        )


class ProfileGroup(Group):
    """Manage the profiles in ~/.untaped/config.yml.

    $UNTAPED_HOME moves the file: it is the config.yml of that folder.

    No command switches profiles: a run reads the ones picked where it runs,
    with `--profile NAME` for one command, `export UNTAPED_PROFILE=NAME` for
    a shell, or `untaped --profile NAME project init` for a folder.
    `untaped profile current` prints the pick.
    """

    commands = (List, Show, Current, Create, Delete, Rename)


__all__ = ["ProfileGroup"]
