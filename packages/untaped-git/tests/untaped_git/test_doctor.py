"""The git doctor rows, `git.version` and `git.earlier-store`, and moving the store by config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untaped.sdk import home, shown_path
from untaped.sdk.testing import install
from untaped_git.plugin import Git
from untaped_git.testing import git_shim


def _version_row() -> tuple[int, dict[str, object]]:
    ran = install(Git).cli(["doctor", "--format", "json"])
    rows = {str(row["check"]): row for row in json.loads(ran.stdout)}
    return ran.exit, rows["git.version"]


def test_a_git_at_the_floor_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git_shim(tmp_path / "bin", monkeypatch, version="2.29.0")
    _, row = _version_row()
    assert (row["status"], row["detail"]) == ("pass", "git 2.29.0 (floor 2.29)")


def test_a_git_below_the_floor_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git_shim(tmp_path / "bin", monkeypatch, version="2.25.1")
    exit_code, row = _version_row()
    assert exit_code == 1
    assert row["status"] == "fail"
    assert "git 2.25.1 is older than 2.29" in str(row["detail"])


def test_no_git_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    _, row = _version_row()
    assert row["status"] == "warn"


def _earlier_row() -> dict[str, object]:
    ran = install(Git).cli(["doctor", "--format", "json"])
    rows = {str(row["check"]): row for row in json.loads(ran.stdout)}
    return rows["git.earlier-store"]


def _default_store() -> Path:
    return home().expanduser() / "plugins" / "git" / "store"


def _worktree(repo: Path, folder: Path, *, ours: bool = True) -> None:
    """``folder``, a worktree of ``repo`` as git records it (``worktrees/<name>``)."""
    admin = repo / "worktrees" / folder.name
    admin.mkdir(parents=True)
    (admin / "gitdir").write_text(f"{folder / '.git'}\n", encoding="utf-8")
    if ours:
        (admin / "untaped-owner").write_text("workspace\n", encoding="utf-8")
    folder.mkdir(parents=True)
    (folder / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")


def _stored(root: Path, name: str) -> Path:
    repo = root / "git.example" / "acme" / name
    (repo / "objects").mkdir(parents=True)
    return repo


def test_the_store_in_its_default_place_has_no_earlier_one() -> None:
    _stored(_default_store(), "api.git")
    row = _earlier_row()
    assert row["status"] == "pass"


def test_a_moved_store_with_nothing_left_behind_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNTAPED_GIT__STORE_DIR", str(tmp_path / "store2"))
    assert _earlier_row()["status"] == "pass"


def test_repos_and_worktrees_left_in_the_default_store_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNTAPED_GIT__STORE_DIR", str(tmp_path / "store2"))
    api = _stored(_default_store(), "api.git")
    _worktree(api, tmp_path / "T1" / "api")
    _worktree(api, tmp_path / "mine" / "api2", ours=False)  # a user's own: not counted
    _stored(_default_store(), "web.git")
    row = _earlier_row()
    assert row["status"] == "warn"
    detail = str(row["detail"])
    assert detail.startswith(
        f"{shown_path(_default_store())}, the repo store before `git.store_dir` named "
    )
    assert "still holds 2 repos (git.example/acme/api, git.example/acme/web)" in detail
    assert f"1 worktree ({tmp_path / 'T1' / 'api'})" in detail
    assert row["fix"] == ["--profile", "default", "config", "unset", "git.store_dir"]


def test_moving_the_store_away_from_its_repos_warns_then_doctor_names_them(
    tmp_path: Path,
) -> None:
    _stored(_default_store(), "api.git")
    installed = install(Git)
    moved = installed.cli(["config", "set", "git.store_dir", str(tmp_path / "store2")])
    assert moved.exit == 0, moved.stderr
    said = " ".join(" ".join(moved.stderr).split())
    assert f"{shown_path(_default_store())} still holds files of git.store" in said
    assert "run `untaped doctor` next" in said
    rows = json.loads(installed.cli(["doctor", "--format", "json"]).stdout)
    (row,) = (row for row in rows if row["check"] == "git.earlier-store")
    assert row["status"] == "warn"
