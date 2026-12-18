"""From picker result to repo arguments; the name validator; the picker request."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from untaped.sdk import UntapedError
from untaped.sdk.contracts import Answers, Ok
from untaped.sdk.prompt import Picked, PickItem, PickResult
from untaped_git.api import Repo
from untaped_workspace.commands.picker import build_request, name_validator, repo_args
from untaped_workspace.domain.models import RepoArg, StoredRepo
from untaped_workspace.infrastructure import ProjectWorkspaceStore
from untaped_workspace.infrastructure.pick_source import RepoPickSource


def test_repo_args_map_settings() -> None:
    result = PickResult(
        title="J-1",
        defaults={"mode": "write", "base": "", "branch": ""},
        picks=(
            Picked(
                item=PickItem(id="acme/api", label="acme/api"),
                settings={"mode": "write", "base": "", "branch": ""},
            ),
            Picked(
                item=PickItem(id="acme/docs", label="acme/docs"),
                settings={"mode": "read-only", "base": "release/2", "branch": ""},
            ),
            Picked(
                item=PickItem(id="acme/web", label="acme/web"),
                settings={"mode": "write", "base": "", "branch": "hotfix"},
            ),
        ),
    )
    assert repo_args(result) == [
        RepoArg(ident="acme/api"),
        RepoArg(ident="acme/docs", read_only=True, base="release/2"),
        RepoArg(ident="acme/web", branch="hotfix"),
    ]


def test_name_validator(tmp_path: Path) -> None:
    store = ProjectWorkspaceStore()
    store.start(tmp_path / "taken", "taken", at=datetime(2026, 10, 1, tzinfo=UTC))
    gone = store.start(tmp_path / "gone", "gone", at=datetime(2026, 10, 1, tzinfo=UTC))
    store.set_archived(gone, datetime(2026, 10, 2, tzinfo=UTC))
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "leftover.txt").write_text("x")
    (tmp_path / "empty").mkdir()
    check = name_validator(store, tmp_path)
    assert check("J-1") is None
    assert check("empty") is None
    assert "invalid workspace name" in (check("a/b") or "")
    assert "already exists" in (check("taken") or "")
    assert check("gone") is None  # create resumes an archived one
    assert "not empty" in (check("old") or "")


def test_name_validator_refuses_a_recorded_project_whose_folder_is_gone(tmp_path: Path) -> None:
    store = ProjectWorkspaceStore()
    store.start(tmp_path / "moved", "moved", at=datetime(2026, 10, 1, tzinfo=UTC))
    (tmp_path / "moved").rename(tmp_path / "elsewhere")
    check = name_validator(store, tmp_path)
    assert "that folder is gone" in (check("moved") or "")


class FakeGit:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def remote_branches(self, url: str) -> list[str]:
        self.calls.append(url)
        return ["main", "release/2"]

    def stored_repos(self) -> list[StoredRepo]:
        return []


def _source(git: FakeGit, refreshes: list[bool | None]) -> RepoPickSource:
    api = Repo(name="acme/api", url="https://h.example/acme/api.git")

    def ask(refresh: bool | None) -> Answers[list[Repo]]:
        refreshes.append(refresh)
        if refresh is True:
            raise UntapedError("offline")
        return Answers([Ok("github", [api])], owner="git", contract="repo_source", method="repos")

    return RepoPickSource(git=git, ask=ask)  # type: ignore[arg-type]


def test_build_request() -> None:
    git, refreshes = FakeGit(), []
    request = build_request(
        heading="New workspace",
        source=_source(git, refreshes),
        template="feature/{name}",
        title="",
        title_label="name",
        validate_title=None,
    )
    assert refreshes == [False]
    assert [item.id for item in request.catalog.items] == ["acme/api"]
    assert [s.key for s in request.settings] == ["mode", "base", "branch"]
    mode, base, branch = request.settings
    assert (mode.choices, mode.default) == (("write", "read-only"), "write")
    assert (base.placeholder, branch.placeholder) == ("default", "from template")
    assert base.complete is not None
    assert list(base.complete("acme/api")) == ["main", "release/2"]
    assert list(base.complete("acme/api")) == ["main", "release/2"]
    assert list(base.complete(None)) == []
    assert git.calls == ["https://h.example/acme/api.git"]
    assert request.subtitle is not None
    assert request.subtitle("", {"branch": ""}) == "branch feature/NAME"
    assert request.subtitle("J-1", {"branch": ""}) == "branch feature/J-1"
    assert request.subtitle("J-1", {"branch": "hotfix"}) == "branch hotfix"
    assert request.adhoc is not None
    assert request.adhoc("git@h:acme/x.git") == PickItem(
        id="git@h:acme/x.git", label="git@h:acme/x.git", description="git URL"
    )
    assert request.adhoc("acme") is None
    assert request.refresh is not None
    assert [item.id for item in request.refresh(False).items] == ["acme/api"]
    with pytest.raises(UntapedError):
        request.refresh(True)
    assert refreshes == [False, None, True]
