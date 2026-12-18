"""Worktree config follows the handle's URL, refuses foreign paths; the store heals and guards."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from git_test_support import StoreError, StoreFor, all_refs, ensure, git
from untaped.sdk import ErrorCategory
from untaped.sdk.testing import install
from untaped_git.plugin import Git
from untaped_git.store import RepoStore
from untaped_git.testing import GitRemote, global_config


def test_a_new_url_spelling_replaces_the_old_rewrite(
    remote: GitRemote, store_for: StoreFor, tmp_path: Path
) -> None:
    old = store_for("workspace", plain_clone=True)
    old.fetch(branches=["main"])
    tree = tmp_path / "ws" / "app"
    old.worktree_add(tree, "refs/remotes/origin/main", branch="fix")
    old.write_worktree_config(tree)

    new_url = "https://git.example/APP.git"
    global_config(f"url.file://{remote.path}.insteadOf", new_url, add=True)
    store_for("workspace", plain_clone=True, url=new_url).write_worktree_config(tree)

    assert git(tree, "remote", "get-url", "origin", bare=False).strip() == f"file://{remote.path}"
    rewrites = git(tree, "config", "--worktree", "--get-regexp", r"^url\.", bare=False)
    assert rewrites.splitlines() == [rewrites.splitlines()[0]]
    assert rewrites.startswith(f"url.{new_url}.insteadof ")


def test_a_foreign_path_is_refused(remote: GitRemote, store_for: StoreFor, tmp_path: Path) -> None:
    store = store_for("workspace", plain_clone=True)
    store.fetch(branches=["main"])
    clone = tmp_path / "mine"
    subprocess.run(["git", "clone", "--quiet", str(remote.path), str(clone)], check=True)

    for call in (
        lambda: store.write_worktree_config(clone),
        lambda: store.checkout(clone, "refs/remotes/origin/main"),
    ):
        with pytest.raises(StoreError, match="is not a worktree of repo store") as caught:
            call()
        assert caught.value.category == ErrorCategory.INVALID
    assert "untaped" not in (clone / ".git" / "config").read_text(encoding="utf-8")


def test_a_worktree_of_another_store_root_names_the_setting(
    remote: GitRemote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNTAPED_HOME", str(tmp_path / "home"))
    tree = tmp_path / "ws" / "app"
    with install(Git).running():
        first = RepoStore.for_url(
            remote.url, plugin="workspace", error=StoreError, plain_clone=True
        )
        first.fetch(branches=["main"])
        first.worktree_add(tree, "refs/remotes/origin/main", branch="fix")
        first.write_worktree_config(tree)
    monkeypatch.setenv("UNTAPED_GIT__STORE_DIR", str(tmp_path / "store2"))

    with install(Git).running():
        moved = RepoStore.for_url(
            remote.url, plugin="workspace", error=StoreError, plain_clone=True
        )
        moved.fetch(branches=["main"])
        with pytest.raises(StoreError, match="is not a worktree of repo store") as caught:
            moved.checkout(tree, "refs/remotes/origin/main")

    hint = str(caught.value.hint)
    assert "`git.store_dir`" in hint
    assert os.path.realpath(first.path) in hint


def test_a_users_own_clone_gets_no_hint_about_the_setting(
    remote: GitRemote, store_for: StoreFor, tmp_path: Path
) -> None:
    store = store_for("workspace", plain_clone=True)
    store.fetch(branches=["main"])
    clone = tmp_path / "mine"
    subprocess.run(["git", "clone", "--quiet", str(remote.path), str(clone)], check=True)

    with pytest.raises(StoreError) as caught:
        store.write_worktree_config(clone)

    assert caught.value.hint is None


def test_an_interrupted_creation_heals(remote: GitRemote, store_for: StoreFor) -> None:
    store = store_for("github")
    ensure(store)
    git(store.path, "config", "--unset", "remote.origin.url")

    store.fetch(branches=["main"])

    assert store.refs() == {"heads/main": remote.oid("main")}


def test_delete_refs_guards_the_symref(store_for: StoreFor) -> None:
    store = store_for("workspace", plain_clone=True)
    store.fetch(branches=["main"])
    before = all_refs(store.path)

    for name in ("heads/HEAD", "heads/a..b", "heads/*"):
        with pytest.raises(StoreError) as caught:
            store.delete_refs([name])
        assert caught.value.category == ErrorCategory.INVALID
    assert all_refs(store.path) == before


@pytest.mark.parametrize(
    "argv",
    [
        ["fetch", "origin"],
        ["-c", "x.y=z", "fetch"],
        ["remote", "update"],
        ["remote", "show", "origin"],
        ["archive", "--remote=origin", "HEAD"],
        ["fetch-pack", "origin"],
        ["push"],
        [],
    ],
)
def test_run_refuses_what_reaches_the_remote(store_for: StoreFor, argv: list[str]) -> None:
    store = store_for("github")
    ensure(store)
    with pytest.raises(ValueError, match="local git subcommand"):
        store.run(argv)


def test_run_allows_local_commands(store_for: StoreFor) -> None:
    store = store_for("github")
    store.fetch(branches=["main"])
    assert store.run(["remote", "get-url", "origin"], capture=True).text.strip()


def test_stripping_a_shared_refspec_repairs_every_sibling_worktree(
    remote: GitRemote, store_for: StoreFor, tmp_path: Path
) -> None:
    """S35: a 10.x repo's shared refspec goes; each worktree keeps an upstream, none is stamped."""
    workspace = store_for("workspace", plain_clone=True)
    workspace.fetch(branches=["*"], tags=["*"], prune=True)
    owned = tmp_path / "ws" / "owned"
    workspace.worktree_add(owned, "refs/remotes/origin/main", branch="owned")
    git(owned, "config", "--worktree", "--unset-all", "remote.origin.fetch", bare=False)
    git(workspace.path, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    old = tmp_path / "ws" / "old"
    git(workspace.path, "worktree", "add", "--quiet", "-b", "old", str(old), "origin/main")
    git(old, "branch", "--quiet", "--set-upstream-to=origin/main", bare=False)

    ensure(store_for("github"))

    assert "remote.origin.fetch" not in git(workspace.path, "config", "--local", "--list")
    for tree in (owned, old):
        fetch = git(tree, "config", "--worktree", "--get", "remote.origin.fetch", bare=False)
        assert fetch.strip() == "+refs/heads/*:refs/remotes/origin/*"
        assert git(tree, "rev-parse", "--abbrev-ref", "@{upstream}", bare=False).strip() == (
            "origin/main"
        )
    owner = subprocess.run(
        ["git", "-C", str(old), "config", "--worktree", "untaped.owner"], capture_output=True
    )
    assert owner.returncode == 1
    assert git(owned, "config", "--worktree", "untaped.owner", bare=False).strip() == "workspace"
