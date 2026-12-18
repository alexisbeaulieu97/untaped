"""``StateDotfilesStore``: clones and placed paths, kept as the plugin's state rows.

What untaped did, which no source can give back: the clone it made for each
git source, every item it applied once, every path it placed, every step it
applied and every working copy it cloned. The machine's choices live in
``config.yml`` instead (``dotfiles.sources``). The rows and the operation lock
are blocks the plugin class holds (:class:`~untaped_dotfiles.plugin.Dotfiles`);
the lock keeps two runs that change files from interleaving. The store also
writes the two status files a prompt segment reads (``status.json`` and the
one-line ``attention``).
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from pathlib import Path

from untaped.sdk.storage import Lock, StateRows, atomic_write
from untaped_dotfiles.models import (
    CloneRecord,
    ItemRecord,
    PlacedRecord,
    RepoRecord,
    StepRecord,
)
from untaped_dotfiles.records import StatusSummary

STATUS_FILE = "status.json"
ATTENTION_FILE = "attention"

#: The clone untaped made for each git source, by source name.
CLONED = StateRows[CloneRecord]()
#: Each item applied here at least once, by ``SOURCE/PKG/ITEM``.
ITEMS = StateRows[ItemRecord]()
#: One row per placed path, by its absolute path.
PLACED = StateRows[PlacedRecord]()
#: One row per step applied here, by ``SOURCE/PKG/ITEM/STEP``.
STEPS = StateRows[StepRecord]()
#: One row per working copy untaped cloned, by its absolute path.
REPOS = StateRows[RepoRecord]()
#: Held by every command that changes files, clones or choices.
CHANGING = Lock(wait=timedelta(minutes=10))


class StateDotfilesStore:
    """:class:`DotfilesStore` over the plugin's state rows; status files go to ``state_dir``."""

    def __init__(self, *, state_dir: Path) -> None:
        self._state_dir = state_dir

    def locked(self) -> AbstractContextManager[None]:
        return CHANGING.locked()

    def clones(self) -> list[CloneRecord]:
        return CLONED.all()

    def get_clone(self, source: str) -> CloneRecord | None:
        return CLONED.get(source)

    def put_clone(self, record: CloneRecord) -> None:
        CLONED.put(record)

    def remove_clone(self, source: str) -> bool:
        return CLONED.delete(source) > 0

    def applied_item(self, owner: tuple[str, str, str]) -> ItemRecord | None:
        return ITEMS.get("/".join(owner))

    def put_applied(
        self, owner: tuple[str, str, str], at: datetime, *, entry: tuple[str, str] | None = None
    ) -> None:
        """Make item ``owner``'s row when it has none; ``entry`` is applied now, so it waits
        no longer."""
        row = ITEMS.get("/".join(owner))
        if row is None:
            ITEMS.put(ItemRecord(item="/".join(owner), first_applied_at=at))
        elif entry in row.waited:
            waited = tuple(each for each in row.waited if each != entry)
            ITEMS.put(row.model_copy(update={"waited": waited}))

    def note_asked(
        self, owner: tuple[str, str, str], entries: Iterable[tuple[str, str]], at: datetime
    ) -> None:
        """Add ``entries`` to the waited ones of item ``owner``, making its row when it has
        none: asked for, and ``pending`` until each is applied."""
        row = ITEMS.get("/".join(owner))
        known = row.waited if row is not None else ()
        waited = tuple(dict.fromkeys((*known, *entries)))
        if row is None:
            ITEMS.put(ItemRecord(item="/".join(owner), first_applied_at=at, waited=waited))
        elif waited != known:
            ITEMS.put(row.model_copy(update={"waited": waited}))

    def forget_applied(self, prefix: tuple[str, ...]) -> None:
        """Forget every item under ``prefix`` (a source, a package or one item), and its
        steps: turned off, or on again. Its working copies stay known: ``forget_repos``."""
        start = "/".join(prefix)
        for row in ITEMS.all():
            if row.item == start or row.item.startswith(start + "/"):
                ITEMS.delete(row.item)
        self.forget_steps(prefix)

    def forget_repos(self, prefix: tuple[str, ...]) -> None:
        """Forget the working copies cloned for ``prefix``: turned off. The folders stay."""
        start = "/".join(prefix)
        for repo in REPOS.all():
            if repo.item == start or repo.item.startswith(start + "/"):
                REPOS.delete(repo.target)

    def placed(self) -> list[PlacedRecord]:
        return PLACED.all()

    def put_placed(self, record: PlacedRecord) -> None:
        PLACED.put(record)

    def remove_placed(self, target: str) -> bool:
        return PLACED.delete(target) > 0

    def steps(self) -> list[StepRecord]:
        return STEPS.all()

    def put_step(self, record: StepRecord) -> None:
        STEPS.put(record)

    def forget_steps(self, prefix: tuple[str, ...]) -> list[StepRecord]:
        """Forget every step under ``prefix`` (a source, package, item or one step); the rows
        forgotten."""
        start = "/".join(prefix)
        gone = [r for r in STEPS.all() if r.step == start or r.step.startswith(start + "/")]
        for row in gone:
            STEPS.delete(row.step)
        return gone

    def repos(self) -> list[RepoRecord]:
        return REPOS.all()

    def put_repo(self, record: RepoRecord) -> None:
        REPOS.put(record)

    def forget_repo(self, target: str) -> None:
        REPOS.delete(target)

    def write_status(self, summary: StatusSummary) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        atomic_write(
            self._state_dir / STATUS_FILE, summary.model_dump_json(indent=2) + "\n", mode=0o600
        )
        atomic_write(self._state_dir / ATTENTION_FILE, f"{summary.attention}\n", mode=0o600)
