"""``dotfiles add``, ``remove`` and ``show``, and the selectors every command takes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dotfiles_test_support import (
    MakeFolder,
    MakeRemote,
    as_json,
    git,
    installed,
    json_rows,
    publish,
    run,
    states,
    subscribe,
)

pytestmark = pytest.mark.usefixtures("dotfiles_env")


def _on(rows: list[dict[str, object]]) -> dict[str, object]:
    return {str(r["name"]): r["on"] for r in rows}


def test_add_turns_a_package_on_with_its_authors_policy(make_remote: MakeRemote) -> None:
    subscribe(make_remote().url)
    result = run(["add", "starship", "--format", "json"])
    assert result.exit_code == 0, result.output
    [row] = json_rows(result)
    assert (row["on"], row["policy"], row["chosen"]) == (True, "sync", False)
    assert "turned on dotfiles/starship" in result.stderr
    assert "untaped dotfiles apply" in result.stderr


def test_add_policy_is_this_machines_choice(make_remote: MakeRemote) -> None:
    subscribe(make_remote().url, "--add", "fish")
    result = run(["add", "fish", "--policy", "manual"])
    [row] = as_json(["show", "fish"])
    assert (row["policy"], row["suggested"], row["chosen"]) == ("manual", "sync", True)
    assert "policy of dotfiles/fish: sync → manual" in result.stderr
    assert "turned on" not in result.stderr  # it was on already
    item = run(["add", "fish/config", "--policy", "once"])
    assert "policy of dotfiles/fish/config: manual → once" in item.stderr, item.output
    [shown] = as_json(["show", "fish"])
    assert shown["policy"] == "manual" and shown["chosen"] is True


def test_add_an_item_turns_its_package_on_with_the_other_items_off(
    make_remote: MakeRemote,
) -> None:
    subscribe(make_remote().url)
    result = run(["add", "claude/skills", "--format", "json"])
    assert result.exit_code == 0, result.output
    assert "with its other items off" in result.stderr
    [shown] = as_json(["show", "claude"])
    assert {i["name"]: i["enabled"] for i in shown["items"]} == {  # type: ignore[union-attr]
        "settings": False,
        "skills": True,
    }
    as_json(["add", "claude/settings"])
    [shown] = as_json(["show", "claude"])
    assert all(i["enabled"] for i in shown["items"])  # type: ignore[union-attr]


def _items(package: str) -> dict[str, tuple[object, object]]:
    """``item → (enabled, policy)`` of ``package``, as ``show`` gives them."""
    [shown] = as_json(["show", package])
    return {i["name"]: (i["enabled"], i["policy"]) for i in shown["items"]}  # type: ignore[union-attr]


def test_add_a_package_turns_on_the_items_that_were_off_and_keeps_their_policies(
    make_remote: MakeRemote,
) -> None:
    subscribe(make_remote().url)
    as_json(["add", "claude/skills", "--policy", "once"])  # claude on, its other item off
    result = run(["add", "claude", "--format", "json"])
    assert result.exit_code == 0, result.output
    assert "turned on dotfiles/claude/settings" in result.stderr
    assert "already on" not in result.stderr
    assert _items("claude") == {"settings": (True, "sync"), "skills": (True, "once")}
    again = run(["add", "claude"])
    assert again.exit_code == 0 and "already on: dotfiles/claude" in again.stderr


def test_add_a_package_whose_every_item_was_turned_off_turns_them_on(
    make_remote: MakeRemote, user_home: Path
) -> None:
    subscribe(make_remote().url)
    as_json(["add", "claude/skills"])
    assert run(["remove", "claude/skills", "--yes"]).exit_code == 0  # on, with nothing on
    result = run(["add", "claude"])
    assert "turned on dotfiles/claude/settings, dotfiles/claude/skills" in result.stderr
    assert _items("claude") == {"settings": (True, "sync"), "skills": (True, "sync")}
    as_json(["apply", "--yes"])
    assert (user_home / ".claude/settings.json").is_file()
    assert (user_home / ".claude/skills/mine/hello/SKILL.md").is_symlink()


def test_add_a_package_that_doesnt_apply_exits_2(make_remote: MakeRemote) -> None:
    subscribe(make_remote().url)
    result = run(["add", "mac"])
    assert result.exit_code == 2 and "macos only" in result.output


def test_show_a_package_prints_it_in_full(make_remote: MakeRemote) -> None:
    """What a package would place, before it is turned on, and what is on after."""
    subscribe(make_remote().url)
    result = run(["show", "git"])
    assert result.exit_code == 0, result.output
    text = result.stdout
    assert "policy   off  (the author suggests sync)" in text
    assert "input    git_email  (no value)" in text
    assert "off ignore" in text and "link  ~/.config/git/ignore" in text
    assert "step  user-email: if `git config --global user.email` doesn't print" in text
    as_json(["add", "git", "--policy", "manual", "--var", "git_email=a@example.com"])
    as_json(["remove", "git/ignore", "--yes"])
    text = run(["show", "git"]).stdout
    assert "policy   manual  (this machine's; steps follow it)" in text
    assert "input    git_email  a@example.com" in text
    assert "off ignore" in text and "on  identity" in text
    assert "runs: git config --global user.email a@example.com" in text
    item = run(["show", "git/identity"]).stdout
    assert "on  identity" in item and "ignore\n" not in item
    assert "│ git " in run(["show", "git", "--columns", "name,on"]).stdout  # a table, as asked


def test_a_package_not_found_lists_the_packages(make_remote: MakeRemote) -> None:
    subscribe(make_remote().url)
    result = run(["add", "fsh"])
    assert result.exit_code == 1
    assert "package not found: 'fsh'" in result.stderr
    assert "known: claude, fish, git, mac, starship" in result.stderr


def test_a_package_file_that_does_not_load_names_the_file_and_the_key(
    make_remote: MakeRemote,
) -> None:
    broken = "version: 1\nitems:\n  rc:\n    files:\n      - {path: a, targt: ~/a}\n"
    result = run(["subscribe", make_remote(packages={"broken": broken}).url])
    assert result.exit_code == 1  # subscribed: the file is reported
    assert result.exit_code == 1
    assert (
        "package dotfiles/broken (.untaped/dotfiles/broken.yml): items.rc.files[0]: "
        "target is required; unknown key targt"
    ) in result.stderr


def test_add_dry_run_writes_nothing(make_remote: MakeRemote) -> None:
    subscribe(make_remote().url)
    result = run(["add", "starship", "--dry-run", "--format", "json"])
    assert result.exit_code == 0, result.output
    assert _on(as_json(["show"]))["starship"] is False
    said = run(["add", "starship", "--policy", "once", "--dry-run"]).stderr
    assert "turns dotfiles/starship on in config.yml" in said
    assert "sets the policy of dotfiles/starship to once in config.yml" in said
    assert "set dotfiles." not in said
    as_json(["add", "claude"])
    said = run(["remove", "claude/skills", "--dry-run"]).stderr
    assert "turns dotfiles/claude/skills off in config.yml" in said
    said = run(["unsubscribe", "dotfiles", "--dry-run"]).stderr
    assert "removes source 'dotfiles' from config.yml" in said


def test_remove_takes_back_and_turns_off(make_remote: MakeRemote, user_home: Path) -> None:
    subscribe(make_remote().url, "--add", "starship", "--add", "claude")
    (user_home / ".claude").mkdir()
    (user_home / ".claude/settings.json").write_text('{"model": "x"}')
    as_json(["apply", "--yes"])
    rows = as_json(["remove", "starship", "claude/settings", "--yes"])
    assert {(r["package"], r["action"]) for r in rows} == {
        ("starship", "deleted"),
        ("claude", "deleted"),
    }
    assert not (user_home / ".config/starship.toml").exists()
    assert json.loads((user_home / ".claude/settings.json").read_text()) == {"model": "x"}
    on = _on(as_json(["show"]))
    assert on["starship"] is False and on["claude"] is True
    assert (user_home / ".claude/skills/mine/hello/SKILL.md").is_symlink()


def test_remove_keeps_an_edited_copy_aside(
    make_remote: MakeRemote, user_home: Path, tmp_path: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship")
    as_json(["apply", "--yes"])
    (user_home / ".config/starship.toml").write_text("edited\n")
    preview = as_json(["remove", "starship", "--dry-run"])
    assert [r["detail"] for r in preview] == ["keeps the edited file aside"]
    [row] = as_json(["remove", "starship", "--yes"])
    assert "kept the edited version at" in str(row["detail"])
    assert [p.read_text() for p in (tmp_path / "kept").rglob("starship.toml")] == ["edited\n"]


def test_remove_keep_files_turns_off_without_touching_files(
    make_remote: MakeRemote, user_home: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship")
    as_json(["apply", "--yes"])
    as_json(["remove", "starship", "--keep-files", "--yes"])
    assert (user_home / ".config/starship.toml").is_file()
    assert _on(as_json(["show"]))["starship"] is False


def test_show_never_shows_a_secret_and_says_where_values_come_from(
    make_folder: MakeFolder,
) -> None:
    folder = make_folder(
        "dots",
        packages={
            "vault": (
                "version: 1\ninputs:\n  token: {secret: true}\n  region: {default: eu}\n"
                "items:\n  login:\n    steps:\n      - name: login\n"
                "        check: {program: vault}\n        run: [vault, login]\n"
                "        stdin: token\n"
            )
        },
        files={},
    )
    subscribe(str(folder), "--add", "vault")
    [row] = as_json(["show", "vault"])
    inputs = {i["name"]: i for i in row["inputs"]}  # type: ignore[union-attr]
    assert (inputs["token"]["value"], inputs["token"]["origin"]) == (None, None)
    assert (inputs["region"]["value"], inputs["region"]["origin"]) == ("eu", "default")
    [item] = row["items"]  # type: ignore[misc]
    [step] = item["steps"]
    assert (step["policy"], step["chosen"], step["stdin"]) == ("manual", False, "token")


def test_a_bare_name_in_two_sources_is_ambiguous(
    make_remote: MakeRemote, make_folder: MakeFolder
) -> None:
    subscribe(make_remote().url)
    subscribe(str(make_folder("work")))
    result = run(["add", "fish"])
    assert result.exit_code == 2
    assert "package 'fish' is in 2 sources: dotfiles/fish, work/fish" in result.output
    [row] = as_json(["add", "work/fish"])
    assert (row["source"], row["on"]) == ("work", True)


def test_two_parts_read_as_source_package_or_package_item(
    make_remote: MakeRemote, make_folder: MakeFolder
) -> None:
    subscribe(make_remote().url)
    [as_package] = as_json(["show", "dotfiles/fish"])
    assert as_package["source"] == "dotfiles" and len(as_package["items"]) == 1  # type: ignore[arg-type]
    [as_item] = as_json(["show", "claude/skills"])
    assert [i["name"] for i in as_item["items"]] == ["skills"]  # type: ignore[union-attr]
    # a source named like a package with an item named like the source's package: both exist
    skills = "version: 1\nitems:\n  x:\n    files:\n      - {path: a, target: ~/a}\n"
    subscribe(str(make_folder("claude", packages={"skills": skills})))
    result = run(["show", "claude/skills"])
    assert result.exit_code == 2
    assert "names package claude/skills and item dotfiles/claude/skills" in result.output


@pytest.mark.parametrize("selector", ["", "a/b/c/d", "a//b", "/a"])
def test_a_malformed_selector_exits_2(make_remote: MakeRemote, selector: str) -> None:
    subscribe(make_remote().url)
    result = run(["show", selector])
    assert result.exit_code == 2


def test_an_unknown_name_exits_1(make_remote: MakeRemote) -> None:
    """A name that does not exist, as the exit codes page says; a malformed one exits 2."""
    subscribe(make_remote().url)
    assert run(["show", "nope"]).exit_code == 1
    item = run(["show", "fish/nope"])
    assert item.exit_code == 1 and "has no item 'nope'" in item.output
    assert run(["show", "dotfiles/fish/nope"]).exit_code == 1
    assert run(["show", "dotfiles/nope/x"]).exit_code == 1
    assert run(["show", "dotfiles/nope"]).exit_code == 1


def test_remove_rewrites_the_status_files_without_what_it_turned_off(
    make_remote: MakeRemote, dotfiles_env: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship", "--add", "fish")
    as_json(["apply", "--yes"])
    as_json(["remove", "starship", "--yes"])
    summary = json.loads((dotfiles_env / "status.json").read_text())
    assert summary["total"] == len(as_json(["status"])) == 3


def test_show_gives_each_file_its_own_state_when_one_path_has_two_targets(
    make_folder: MakeFolder, user_home: Path
) -> None:
    two = (
        "version: 1\nitems:\n  agents:\n    files:\n"
        "      - {path: a.txt, target: ~/one.txt, mode: copy}\n"
        "      - {path: a.txt, target: ~/two.txt, mode: copy}\n"
    )
    subscribe(
        str(make_folder("dots", packages={"two": two}, files={"a.txt": "a\n"})), "--add", "two"
    )
    as_json(["apply", "--yes"])
    (user_home / "two.txt").write_text("edited\n")
    [row] = as_json(["show", "two"])
    [item] = row["items"]  # type: ignore[misc]
    assert [f["state"] for f in item["files"]] == ["applied", "modified"]


def _renamed(make_remote: MakeRemote) -> None:
    """``starship`` applied, then its package file renamed ``prompt`` in the source and
    ``prompt`` turned on: the same target, under another package."""
    remote = make_remote()
    subscribe(remote.url, "--add", "starship")
    as_json(["apply", "--yes"])
    git(remote.work, "mv", ".untaped/dotfiles/starship.yml", ".untaped/dotfiles/prompt.yml")
    publish(remote, {}, "rename starship to prompt")
    assert run(["apply", "--yes"]).exit_code == 3  # fetched: starship left its source
    as_json(["add", "prompt"])
    assert states(["prompt"]) == {"~/.config/starship.toml": "applied"}


@pytest.mark.parametrize("applied", [False, True])
def test_remove_leaves_a_target_another_package_places_now(
    make_remote: MakeRemote, user_home: Path, applied: bool
) -> None:
    _renamed(make_remote)
    if applied:
        assert [r["action"] for r in as_json(["apply", "--yes"])] == ["unchanged"]
    preview = run(["remove", "dotfiles/starship", "--dry-run", "--format", "json"])
    assert "starship.toml" not in preview.stdout
    removed = run(["remove", "dotfiles/starship", "--yes", "--format", "json"])
    assert removed.exit_code == 0, removed.output
    assert "starship.toml" not in removed.stdout
    assert (user_home / ".config/starship.toml").is_file()
    assert states() == {"~/.config/starship.toml": "applied"}
    [row] = as_json(["remove", "prompt", "--yes"])  # the package that places it takes it back
    assert (row["package"], row["action"]) == ("prompt", "deleted")
    assert not (user_home / ".config/starship.toml").exists()


@pytest.mark.parametrize("through", ["apply", "remove"])
def test_a_target_another_package_took_over_is_recorded_as_that_packages(
    make_remote: MakeRemote, through: str
) -> None:
    _renamed(make_remote)
    if through == "apply":
        as_json(["apply", "--yes"])
    else:
        assert run(["remove", "dotfiles/starship", "--yes"]).exit_code == 0
    ran = installed().cli(["config", "unset", "dotfiles.sources.dotfiles.packages.prompt"])
    assert int(ran.exit) == 0, ran.stderr
    [row] = [r for r in as_json(["status"]) if r["entry"] == "~/.config/starship.toml"]
    assert (row["package"], row["state"]) == ("prompt", "off")
