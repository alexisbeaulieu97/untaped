"""Pure workspace domain: names, directories, branches, archive safety, records."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from untaped.sdk import UsageError
from untaped_workspace.domain.models import RepoSpec, WorkspaceMeta, WorktreeStatus
from untaped_workspace.domain.naming import (
    assign_dirs,
    branch_for,
    repo_identity,
    validate_workspace_name,
)
from untaped_workspace.domain.safety import NOT_STORED, SUBMODULES, archive_blockers, archive_hint
from untaped_workspace.records import RepoStatus


@pytest.mark.parametrize("name", ["KITE-1234", "feature_x", "a.b"])
def test_valid_workspace_names(name: str) -> None:
    assert validate_workspace_name(name) == name


@pytest.mark.parametrize("name", ["", ".hidden", "a/b", "..", "has space", "x:y"])
def test_invalid_workspace_names(name: str) -> None:
    with pytest.raises(UsageError):
        validate_workspace_name(name)


@pytest.mark.parametrize("name", [".x", ".."])
def test_a_name_starting_with_a_dot_says_so(name: str) -> None:
    with pytest.raises(UsageError) as refused:
        validate_workspace_name(name)
    assert str(refused.value) == f"invalid workspace name '{name}': it must not start with '.'"


def test_a_decomposed_name_is_its_composed_spelling() -> None:
    assert validate_workspace_name("cafe\u0301") == "caf\u00e9"


def test_a_name_too_long_for_a_directory_says_so() -> None:
    assert validate_workspace_name("x" * 128) == "x" * 128
    with pytest.raises(UsageError, match="at most 128 bytes"):
        validate_workspace_name("x" * 129)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:acme/api.git", ("acme", "api")),
        ("https://github.com/acme/api.git", ("acme", "api")),
        ("https://github.com/acme/api", ("acme", "api")),
        ("file:///tmp/remotes/web.git", ("remotes", "web")),
        ("/srv/git/tool.git", ("git", "tool")),
    ],
)
def test_repo_identity(url: str, expected: tuple[str, str]) -> None:
    assert repo_identity(url) == expected


def _spec(name: str, dir: str) -> RepoSpec:
    return RepoSpec(url=f"https://h/{name}.git", name=name, dir=dir, branch="b", base="main")


def test_dirs_use_the_repo_name() -> None:
    assert assign_dirs([("acme", "api"), ("acme", "web")], existing=[]) == ["api", "web"]


def test_colliding_names_use_owner_prefix() -> None:
    assert assign_dirs([("acme", "api"), ("other", "api")], existing=[]) == ["api", "other-api"]


def test_collision_with_an_existing_dir() -> None:
    assert assign_dirs([("other", "api")], existing=[_spec("acme/api", "api")]) == ["other-api"]


def test_clash_without_an_owner_still_gets_a_free_dir() -> None:
    dirs = assign_dirs([("", "api")], existing=[_spec("acme/api", "api")])
    assert dirs[0] != "api"


def test_branch_template() -> None:
    assert branch_for("feature/{name}", "KITE-1") == "feature/KITE-1"
    assert branch_for("{name}", "KITE-1") == "KITE-1"


CLEAN = WorktreeStatus(
    branch="b", upstream=None, ahead=0, behind=0, modified=0, untracked=0, stashed=0, unpushed=0
)


def test_clean_pushed_repo_has_no_blockers() -> None:
    assert archive_blockers(CLEAN) == ()


def test_every_blocker_is_reported() -> None:
    dirty = CLEAN.model_copy(
        update={"modified": 2, "untracked": 1, "stashed": 1, "unpushed": 3, "submodules": True}
    )
    assert archive_blockers(dirty) == (
        "uncommitted changes",
        "1 stash entry",
        "3 commits not pushed",
        SUBMODULES,
    )


def test_read_only_repos_block_on_unpushed_commits() -> None:
    detached = CLEAN.model_copy(update={"branch": None, "unpushed": 3})
    assert archive_blockers(detached) == ("3 commits not pushed",)


def test_missing_worktree_has_no_blockers() -> None:
    assert archive_blockers(None) == ()


def _blocked(blockers: tuple[str, ...], branch: str | None = "J-1") -> RepoStatus:
    return RepoStatus(
        workspace="w",
        repo="acme/api",
        dir="api",
        target_path=Path("/tmp/w/api"),
        branch=branch,
        base="main",
        read_only=branch is None,
        state="ok",
        blockers=blockers,
    )


def test_hint_for_local_work_is_commit_and_push() -> None:
    hint = archive_hint([_blocked(("uncommitted changes", "1 commit not pushed"))])
    assert hint == "commit and push your changes"


def test_hint_for_unpushed_read_only_commits_says_to_branch_and_push() -> None:
    hint = archive_hint([_blocked(("1 commit not pushed",), branch=None)])
    assert hint == (
        "create a branch for the commits in the read-only repo and push it "
        "(git switch -c NAME && git push -u origin NAME)"
    )


def test_hint_for_stashes_names_the_branch_and_protects_other_stashes() -> None:
    hint = archive_hint([_blocked(("1 stash entry",), branch="J-1")])
    assert "pop or drop the stashes you made on J-1" in hint
    assert "never drop those" in hint
    assert "--force" not in hint


@pytest.mark.parametrize("blocker", [NOT_STORED, SUBMODULES, "git state unreadable: boom"])
def test_hint_for_unverifiable_repos_is_check_by_hand(blocker: str) -> None:
    assert archive_hint([_blocked((blocker,))]) == "check the repo by hand, then pass --force"


def test_hints_combine_once_per_kind() -> None:
    rows = [
        _blocked(("uncommitted changes",)),
        _blocked(("2 commits not pushed", SUBMODULES)),
        _blocked((NOT_STORED,)),
    ]
    assert archive_hint(rows) == (
        "commit and push your changes; check the repo by hand, then pass --force"
    )


def test_records_round_trip() -> None:
    meta = WorkspaceMeta(
        name="w", project="p1", created_by="workspace", created_at=datetime(2026, 10, 1, tzinfo=UTC)
    )
    assert WorkspaceMeta.model_validate(meta.model_dump(mode="json")) == meta
    spec = _spec("acme/api", "api")
    assert RepoSpec.model_validate(spec.model_dump(mode="json")) == spec
    row = RepoStatus(
        workspace="w",
        repo="acme/api",
        dir="api",
        target_path=Path("/tmp/w/api"),
        branch="b",
        base="main",
        read_only=False,
        state="ok",
    )
    assert row.blockers == ()
