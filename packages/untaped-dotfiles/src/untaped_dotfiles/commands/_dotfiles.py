"""What every dotfiles command shares: the use cases wired for this run, and the summary rows."""

from __future__ import annotations

import platform
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from untaped.sdk import (
    Command,
    ConfigError,
    Confirm,
    PreviewItem,
    UntapedError,
    command_line,
    key,
    run_hint,
)
from untaped_dotfiles.applier import Applier
from untaped_dotfiles.catalog import Catalog, Offer, Selection, gone_error
from untaped_dotfiles.inventory import Inventory, Placement
from untaped_dotfiles.models import Machine
from untaped_dotfiles.placer import FilesystemPlacer
from untaped_dotfiles.records import ApplyOutcome, Package
from untaped_dotfiles.repos import Repos
from untaped_dotfiles.settings import (
    CLONES,
    KEPT,
    PROMPT,
    DotfilesSettings,
    ItemChoice,
    Os,
    PackageChoice,
)
from untaped_dotfiles.sources import Clones, Sources
from untaped_dotfiles.status import Evaluator, Reading, StatusReader
from untaped_dotfiles.step_kinds import StepKinds
from untaped_dotfiles.step_runner import StepRunner
from untaped_dotfiles.steps import Steps
from untaped_dotfiles.store import StateDotfilesStore

_OS: dict[str, Os] = {"darwin": "macos", "linux": "linux", "windows": "windows"}


def utc_now() -> datetime:
    return datetime.now(UTC)


def detect_os(settings: DotfilesSettings) -> Os:
    if settings.os is not None:
        return settings.os
    found = _OS.get(platform.system().lower())
    if found is None:
        from untaped.core.api import Set  # noqa: PLC0415 - core's commands load only here

        raise ConfigError(
            f"unknown operating system {platform.system()!r}",
            hint=f"{run_hint(Set.spelled(key(DotfilesSettings).os, 'linux'))} (or macos, windows)",
        )
    return found


@dataclass(frozen=True)
class Services:
    """Every use case, wired to the real adapters for this run's settings."""

    home: Path
    store: StateDotfilesStore
    clones: Clones
    sources: Sources
    catalog: Catalog
    placer: FilesystemPlacer
    inventory: Inventory
    evaluator: Evaluator
    reader: StatusReader
    applier: Applier
    steps: Steps
    repos: Repos

    def reading(
        self,
        placements: Sequence[Placement],
        selections: Sequence[Selection] | None,
        *,
        include_excluded: bool = False,
    ) -> Reading:
        """The status rows of ``placements`` and of the steps and working copies of
        ``selections`` (every package that is on when ``None``); a step's stored check runs
        here."""
        files = self.reader.read(placements)
        steps = [
            entry
            for entry in self.steps.entries(selections)
            if include_excluded or entry.excluded is None
        ]
        repos = [
            entry
            for entry in self.repos.entries(selections, placements=placements)
            if include_excluded or entry.excluded is None
        ]
        return files.joined(*self.steps.status_rows(steps)).joined(*self.repos.status_rows(repos))

    def refresh_status(self) -> None:
        """Rewrite status.json and attention after a change, so a prompt segment is current."""
        self.catalog.forget()
        self.evaluator.reset()
        resolved = self.inventory.placements()
        reading = self.reading(resolved.placements, None)
        problems = len(resolved.problems) + len(self.catalog.problems)
        self.store.write_status(self.reader.summary(reading, problems=problems))


class DotfilesCommand(Command[DotfilesSettings]):
    """A command over this machine's dotfiles, through the profile's ``dotfiles`` settings."""

    def services(self, settings: DotfilesSettings | None = None) -> Services:
        """The use cases, wired for this run (with ``settings`` when the command changed them)."""
        settings = settings or self.settings
        home = Path.home().resolve()
        store = StateDotfilesStore(state_dir=PROMPT.path.resolve())
        clones = Clones(
            store, plugin=self.ctx.plugin, clones_dir=CLONES.path.resolve(), now=utc_now
        )
        sources = Sources(settings.sources, store, clones)
        folder = self.ctx.plugin.committed("dotfiles").as_posix()
        catalog = Catalog(sources, folder=folder)
        placer = FilesystemPlacer(home=home, kept_dir=KEPT.path.resolve(), now=utc_now)
        machine = Machine(os=detect_os(settings), tags=frozenset(settings.tags))
        inventory = Inventory(catalog, store, home=home, machine=machine)
        evaluator = Evaluator(store, clones, placer, inventory)
        return Services(
            home=home,
            store=store,
            clones=clones,
            sources=sources,
            catalog=catalog,
            placer=placer,
            inventory=inventory,
            evaluator=evaluator,
            reader=StatusReader(evaluator, now=utc_now),
            applier=Applier(store, placer, inventory, evaluator, now=utc_now),
            steps=Steps(inventory, store, self._runner(home), now=utc_now),
            repos=Repos(inventory, store, now=utc_now),
        )

    def _runner(self, home: Path) -> StepRunner:
        """The step runner, finding step kinds among this run's installed plugins."""
        return StepRunner(home=home, kinds=StepKinds(lambda: self.ctx.plugins))

    def nothing_on(self, svc: Services, selections: Sequence[Selection] | None = None) -> str:
        """What an empty list says: which named package or item is off, or that none is on,
        with the command that comes next."""
        from untaped_dotfiles.commands.packages import Add  # noqa: PLC0415 - a cycle
        from untaped_dotfiles.commands.sources import Subscribe  # noqa: PLC0415 - a cycle

        if selections:
            off = [s.spelled for s in selections if not _selection_on(s)]
            if not off:
                return "No entries found."
            verb = "is" if len(off) == 1 else "are"
            return f"{', '.join(off)} {verb} off: {run_hint(Add.spelled(*off))}."
        if svc.sources.names:
            return f"No package is on: {run_hint(Add.spelled('PKG'))}."
        subscribe = run_hint(Subscribe.spelled("SOURCE"))
        return f"No package is on: {subscribe}, then `{command_line(Add.spelled('PKG'))}`."

    def report(self, problems: Sequence[tuple[str, UntapedError]]) -> None:
        """Each problem on stderr, named; each counts toward the exit code."""
        for item, exc in problems:
            self.ctx.diag.failure(exc, item=item)

    def report_sources(self, catalog: Catalog) -> None:
        """Each source that couldn't be opened, on stderr; each counts toward the exit code."""
        self.report(sorted(catalog.problems.items()))

    def report_rows(self, rows: Sequence[ApplyOutcome]) -> None:
        """Each row's error on stderr, named by its package, item and entry."""
        for row in rows:
            if row.error is not None:
                self.ctx.diag.failure(row.error, item=f"{row.package}/{row.item} {row.entry}")


def _selection_on(selection: Selection) -> bool:
    offer, item = selection.offer, selection.item
    return offer.item_on(item) if item is not None else offer.on


def planned_choice(
    spelled: str, before: PackageChoice | None, after: PackageChoice | None
) -> list[str]:
    """What writing ``after`` over ``before`` changes for a package, in plain words, as a plan:
    the lines a preview shows before ``config.yml`` is written (``turns dotfiles/git on``)."""
    if after is None:
        return [f"turns {spelled} off in config.yml"] if before is not None else []
    said = [f"turns {spelled} on"] if before is None else []
    before = before or PackageChoice()
    if after.policy != before.policy:
        said.append(f"sets the policy of {spelled} to {after.policy or "the author's"}")
    for item in dict.fromkeys([*before.items, *after.items]):
        was, now = before.items.get(item, ItemChoice()), after.items.get(item, ItemChoice())
        if was.enabled != now.enabled:
            said.append(f"turns {spelled}/{item} {'on' if now.enabled else 'off'}")
        if was.policy != now.policy:
            said.append(f"sets the policy of {spelled}/{item} to {now.policy or "the package's"}")
    for name in dict.fromkeys([*before.inputs, *after.inputs]):
        if before.inputs.get(name) != after.inputs.get(name):
            verb = "keeps" if name in after.inputs else "forgets"
            said.append(f"{verb} the answer to {name} for {spelled}")
    return [f"{line} in config.yml" for line in said]


def preview_rows(confirm: Confirm, rows: Sequence[ApplyOutcome]) -> list[PreviewItem]:
    """``rows`` as a preview's table on stderr, but none under ``--dry-run``: the run prints
    them on stdout then, and the same table twice reads as two plans."""
    return [list(rows)] if rows and not confirm.dry_run else []


def package_row(offer: Offer, machine: Machine) -> Package:
    """``offer`` as a ``Package`` row; a file that doesn't load carries its error."""
    from untaped.sdk import Failure  # noqa: PLC0415 - kept beside its only use

    policy, chosen = offer.policy
    package = offer.package
    error = gone_error(offer) if offer.gone else offer.error
    return Package(
        source=offer.source.name,
        name=offer.name,
        on=offer.on,
        policy=policy if offer.on else None,
        suggested=package.policy if package is not None else None,
        chosen=chosen,
        items=len(package.items) if package is not None else 0,
        description=package.description if package is not None else "",
        excluded=offer.exclusion(machine),
        error=Failure.from_exception(error, message=str(error)) if error is not None else None,
    )
