"""``dotfiles apply`` end to end: placing, following a source and refusing local edits."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from dotfiles_test_support import (
    FILES,
    MakeFolder,
    MakeRemote,
    answered,
    as_json,
    git,
    installed,
    json_rows,
    publish,
    run,
    states,
    subscribe,
)
from untaped.sdk.testing import ScriptedTerminal

pytestmark = pytest.mark.usefixtures("dotfiles_env")


def test_apply_dry_run_writes_nothing(make_remote: MakeRemote, user_home: Path) -> None:
    subscribe(make_remote().url, "--add", "starship")
    rows = as_json(["apply", "--dry-run"])
    assert [(r["action"], r["state"]) for r in rows] == [("planned", "pending")]
    assert not (user_home / ".config" / "starship.toml").exists()
    assert states() == {"~/.config/starship.toml": "pending"}


def test_a_dry_run_prints_its_rows_once(make_remote: MakeRemote, user_home: Path) -> None:
    """The rows go to stdout alone: a preview table on stderr too would read twice."""
    subscribe(make_remote().url, "--add", "starship")
    as_json(["apply", "--yes"])
    (user_home / ".config/starship.toml").write_text("edited\n")
    dry = run(["apply", "starship", "--force", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert dry.stdout.count("~/.config/starship.toml") == 1
    assert "planned" not in dry.stderr
    assert "-edited" in dry.stderr  # the diff stays on stderr
    for args in (["remove", "starship"], ["unsubscribe", "dotfiles"]):
        dry = run([*args, "--dry-run"])
        assert dry.exit_code == 0, dry.output
        assert "planned" in dry.stdout and "planned" not in dry.stderr


def test_apply_places_links_per_child_copies_and_merges(
    make_remote: MakeRemote, user_home: Path, tmp_path: Path
) -> None:
    subscribe(make_remote().url, "--add", "fish", "--add", "starship", "--add", "claude")
    conf = user_home / ".config" / "fish" / "conf.d"
    conf.mkdir(parents=True)
    (conf / "fisher.fish").write_text("# fisher's own file\n")
    (user_home / ".claude").mkdir()
    (user_home / ".claude" / "settings.json").write_text(
        '{"model": "x", "enabledPlugins": {"a": 1}}'
    )
    rows = as_json(["apply", "--yes"])
    assert {r["action"] for r in rows} == {"created"}
    assert not conf.is_symlink() and (conf / "fisher.fish").read_text() == "# fisher's own file\n"
    clone = tmp_path / "clones" / "dotfiles"
    assert os.readlink(conf / "abbr.fish") == str(clone / "fish/conf.d/abbr.fish")
    assert os.readlink(user_home / ".config/fish/config.fish") == str(clone / "fish/config.fish")
    assert (user_home / ".config/starship.toml").read_text().startswith("[character]")
    assert not (user_home / ".config/starship.toml").is_symlink()
    settings = json.loads((user_home / ".claude/settings.json").read_text())
    assert settings == {"model": "x", "enabledPlugins": {"a": 1, "mine": True}, "theme": "dark"}
    assert os.readlink(user_home / ".agents/skills/mine/hello/SKILL.md").endswith("hello/SKILL.md")
    assert os.readlink(user_home / ".claude/skills/mine/hello/SKILL.md").endswith("hello/SKILL.md")
    assert set(states().values()) == {"applied"}
    assert [r["action"] for r in as_json(["apply", "--yes"])] == ["unchanged"] * 7


def test_apply_takes_selectors(make_remote: MakeRemote, user_home: Path) -> None:
    subscribe(make_remote().url, "--add", "fish", "--add", "starship")
    rows = as_json(["apply", "starship", "--yes"])
    assert [r["package"] for r in rows] == ["starship"]
    assert not (user_home / ".config/fish/config.fish").exists()


def test_apply_keeps_a_foreign_file_aside(
    make_remote: MakeRemote, user_home: Path, tmp_path: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship")
    target = user_home / ".config" / "starship.toml"
    target.parent.mkdir(parents=True)
    target.write_text("mine\n")
    assert states() == {"~/.config/starship.toml": "foreign"}
    [row] = as_json(["apply", "--yes"])
    assert row["action"] == "created" and "kept the previous version at" in str(row["detail"])
    [kept] = list((tmp_path / "kept").rglob("starship.toml"))
    assert kept.read_text() == "mine\n"
    assert kept.relative_to(tmp_path / "kept").parts[:3] == ("dotfiles", "starship", "config")


def test_apply_adopts_a_link_already_in_place_without_keeping_it_aside(
    make_folder: MakeFolder, user_home: Path, tmp_path: Path
) -> None:
    folder = make_folder("dots")
    subscribe(str(folder), "--add", "fish")
    target = user_home / ".config/fish/config.fish"
    target.parent.mkdir(parents=True)
    target.symlink_to(folder / "fish/config.fish")
    rows = {r["entry"]: r for r in as_json(["apply", "--yes"])}
    row = rows["~/.config/fish/config.fish"]
    assert (row["action"], row["detail"]) == (
        "created",
        "already linked; untaped places it from now on",
    )
    assert not (tmp_path / "kept").exists()
    assert states()["~/.config/fish/config.fish"] == "applied"


def test_paths_under_home_read_with_a_tilde(
    make_remote: MakeRemote,
    make_folder: MakeFolder,
    user_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UNTAPED_DOTFILES__KEPT_DIR", str(user_home / "kept"))
    monkeypatch.setenv("UNTAPED_DOTFILES__CLONES_DIR", str(user_home / "clones"))
    subscribe(make_remote().url, "--add", "starship", "--add", "fish")
    (user_home / ".config").mkdir()
    (user_home / ".config/starship.toml").write_text("mine\n")
    rows = {r["entry"]: r for r in as_json(["apply", "--yes"])}
    assert "kept the previous version at ~/kept/" in str(rows["~/.config/starship.toml"]["detail"])
    (user_home / ".config/fish/config.fish").write_text("edited through the link\n")
    refused = run(["unsubscribe", "dotfiles", "--yes"])
    assert "git -C ~/clones/dotfiles checkout -- ." in refused.stderr, refused.output
    folder = shutil.copytree(make_folder("dots"), user_home / "dots")
    said = run(["subscribe", str(folder)])
    assert "local folder ~/dots" in said.stderr, said.output


def test_apply_without_a_terminal_needs_yes_and_a_decline_changes_nothing(
    make_remote: MakeRemote, user_home: Path, terminal: ScriptedTerminal
) -> None:
    subscribe(make_remote().url, "--add", "starship")
    result = run(["apply"])
    assert result.exit_code == 2 and "--yes" in result.output
    declined = answered(terminal, False, ["apply"])
    assert declined.exit_code == 1
    assert not (user_home / ".config/starship.toml").exists()


def test_apply_refuses_a_local_edit_unless_forced(make_remote: MakeRemote, user_home: Path) -> None:
    subscribe(make_remote().url, "--add", "starship")
    as_json(["apply", "--yes"])
    target = user_home / ".config/starship.toml"
    target.write_text("edited\n")
    reported = run(["apply", "--yes", "--format", "json"])  # by its policy: a person decides
    assert reported.exit_code == 3, reported.output
    [row] = json_rows(reported)
    assert row["action"] == "skipped" and "apply dotfiles/starship/config --force" in str(
        row["detail"]
    )
    refused = run(["apply", "starship", "--yes", "--format", "json"])
    assert refused.exit_code == 1
    assert [r["action"] for r in json_rows(refused)] == ["conflict"]
    assert target.read_text() == "edited\n"
    said = run(["apply", "starship", "--yes"])
    assert said.exit_code == 1
    assert "error: edited on this machine, so not replaced: ~/.config/starship.toml" in said.stderr
    assert "untaped dotfiles apply starship --force" in said.stderr
    assert "kept aside" in said.stderr
    dry = run(["apply", "starship", "--dry-run", "--format", "json"])
    assert dry.exit_code == 1
    [row] = as_json(["apply", "starship", "--yes", "--force"])
    assert row["action"] == "updated" and target.read_text().startswith("[character]")


def test_apply_moves_the_clone_and_places_what_the_source_holds_now(
    make_remote: MakeRemote, user_home: Path, tmp_path: Path
) -> None:
    remote = make_remote()
    subscribe(remote.url, "--add", "fish", "--add", "starship")
    as_json(["apply", "--yes"])
    head = publish(
        remote,
        {"fish/config.fish": "set -gx EDITOR hx\n", "starship.toml": "new\n"},
    )
    rows = {r["entry"]: r for r in as_json(["apply", "--yes"])}
    assert rows["~/.config/starship.toml"]["action"] == "updated"
    assert rows["~/.config/fish/config.fish"]["action"] == "updated"
    assert git(tmp_path / "clones" / "dotfiles", "rev-parse", "HEAD") == head
    assert (user_home / ".config/fish/config.fish").read_text() == "set -gx EDITOR hx\n"
    assert (user_home / ".config/starship.toml").read_text() == "new\n"


def test_apply_reads_the_packages_as_just_fetched(make_remote: MakeRemote, user_home: Path) -> None:
    remote = make_remote()
    subscribe(remote.url, "--add", "starship")
    publish(
        remote,
        {
            ".untaped/dotfiles/starship.yml": (
                "version: 1\nitems:\n  config:\n    files:\n"
                "      - {path: starship.toml, target: ~/.starship.toml, mode: copy}\n"
            )
        },
    )
    [row] = as_json(["apply", "--yes"])
    assert row["entry"] == "~/.starship.toml" and (user_home / ".starship.toml").is_file()


def test_apply_takes_back_an_orphaned_child_and_leaves_foreign_files(
    make_remote: MakeRemote, user_home: Path
) -> None:
    remote = make_remote()
    subscribe(remote.url, "--add", "fish")
    as_json(["apply", "--yes"])
    conf = user_home / ".config/fish/conf.d"
    (conf / "mine.fish").write_text("mine\n")
    git(remote.work, "rm", "-q", "fish/conf.d/path.fish")
    publish(remote, {}, "drop path.fish")
    rows = {r["entry"]: r for r in as_json(["apply", "--yes"])}
    assert rows["~/.config/fish/conf.d/path.fish"]["action"] == "deleted"
    assert not (conf / "path.fish").is_symlink()
    assert (conf / "mine.fish").read_text() == "mine\n"


def test_a_folder_source_is_read_as_it_stands(make_folder: MakeFolder, user_home: Path) -> None:
    folder = make_folder("dots")
    subscribe(str(folder), "--add", "fish")
    as_json(["apply", "--yes"])
    assert os.readlink(user_home / ".config/fish/config.fish") == str(
        folder.resolve() / "fish/config.fish"
    )
    (folder / "fish/config.fish").write_text("edited in place\n")
    assert states()["~/.config/fish/config.fish"] == "applied"


def test_apply_reports_a_failed_fetch_and_exits_1(make_remote: MakeRemote, user_home: Path) -> None:
    remote = make_remote()
    subscribe(remote.url, "--add", "starship")
    remote.path.rename(remote.path.with_name("gone.git"))
    result = run(["apply", "--yes"])
    assert result.exit_code == 1, result.output
    assert "dotfiles" in result.stderr
    dry = run(["apply", "--dry-run"])
    assert dry.exit_code == 0, dry.output


def test_a_new_machine_clones_on_apply(
    make_remote: MakeRemote, user_home: Path, tmp_path: Path
) -> None:
    """A ``config.yml`` copied to a new machine names the sources; ``apply`` clones them."""
    remote = make_remote()
    ran = installed().cli(["config", "set", "dotfiles.sources.dotfiles.url", remote.url])
    assert int(ran.exit) == 0, ran.stderr
    ran = installed().cli(
        ["config", "set", "dotfiles.sources.dotfiles.packages.starship.policy", "sync"]
    )
    assert int(ran.exit) == 0, ran.stderr
    result = run(["apply", "--yes", "--format", "json"])
    assert result.exit_code == 0, result.output
    assert "cloned 'dotfiles' at main" in result.stderr
    assert (user_home / ".config/starship.toml").is_file()
    assert (tmp_path / "clones" / "dotfiles" / "starship.toml").is_file()


def test_an_input_with_no_value_leaves_its_entries_pending(
    make_remote: MakeRemote, user_home: Path
) -> None:
    subscribe(make_remote().url, "--add", "git")
    rows = {r["entry"]: r for r in as_json(["status"])}
    waiting = rows["~/.config/git/{{ git_profile }}.inc"]
    assert waiting["state"] == "pending"
    assert "add dotfiles/git --var git_profile=VALUE" in str(waiting["detail"])
    result = run(["apply", "--yes", "--format", "json"])
    assert result.exit_code == 3, result.output
    rows = json_rows(result)
    assert [r["entry"] for r in rows if r["kind"] == "file"] == ["~/.config/git/ignore"]
    assert "git_profile" in result.stderr
    ran = installed().cli(
        ["config", "set", "dotfiles.sources.dotfiles.packages.git.inputs.git_profile", "work"]
    )
    assert int(ran.exit) == 0, ran.stderr
    as_json(["apply", "--yes"])
    assert (user_home / ".config/git/work.inc").is_symlink()


def test_a_default_renders_a_target(make_remote: MakeRemote, user_home: Path) -> None:
    subscribe(make_remote().url, "--add", "claude")
    as_json(["apply", "--yes"])
    assert (user_home / ".claude/settings.json").is_file()


def test_an_excluded_item_is_not_placed(make_remote: MakeRemote, user_home: Path) -> None:
    subscribe(make_remote().url, "--add", "claude")
    ran = installed().cli(["config", "set", "dotfiles.tags", '["claude-plugin-dev"]'])
    assert int(ran.exit) == 0, ran.stderr
    rows = as_json(["apply", "--yes"])
    assert {r["item"] for r in rows} == {"skills"}
    assert {r["state"] for r in as_json(["status", "--excluded"]) if r["item"] == "settings"} == {
        "excluded"
    }


def test_files_unchanged_keep_their_contents(make_remote: MakeRemote, user_home: Path) -> None:
    subscribe(make_remote().url, "--add", "starship")
    as_json(["apply", "--yes"])
    assert (user_home / ".config/starship.toml").read_text() == FILES["starship.toml"]


_SHARED = """\
version: 1
items:
  config:
    files:
      - {path: a.txt, target: ~/.config/starship.toml, mode: copy}
"""
_LINK = """\
version: 1
policy: sync
items:
  config:
    files:
      - {path: a.txt, target: ~/a.txt}
"""


def test_a_clone_with_local_changes_fails_its_source_and_the_rest_applies(
    make_remote: MakeRemote, make_folder: MakeFolder, user_home: Path, tmp_path: Path
) -> None:
    remote = make_remote()
    subscribe(remote.url, "--add", "fish", "--add", "starship")
    as_json(["apply", "--yes"])
    (user_home / ".config/fish/config.fish").write_text("local edit\n")  # lands in the clone
    publish(remote, {"fish/config.fish": "upstream\n", "starship.toml": "new\n"})
    subscribe(str(make_folder("other", packages={"mine": _LINK}, files={"a.txt": "a\n"})))
    as_json(["add", "mine"])
    preview = run(["apply", "--dry-run", "--format", "json"])
    assert {r["entry"]: r["action"] for r in json_rows(preview)}["~/.config/starship.toml"] == (
        "failed"
    )
    result = run(["apply", "--yes", "--format", "json"])
    assert result.exit_code == 1, result.output
    assert "has local changes" in result.stderr and "checkout -- ." in result.stderr
    rows = {r["entry"]: r["action"] for r in json_rows(result)}
    assert rows["~/.config/starship.toml"] == "failed"
    assert rows["~/a.txt"] == "created"
    assert (user_home / "a.txt").is_symlink()
    assert (user_home / ".config/starship.toml").read_text() == FILES["starship.toml"]
    assert (tmp_path / "clones/dotfiles/fish/config.fish").read_text() == "local edit\n"


def test_a_package_that_leaves_its_source_is_taken_back(
    make_remote: MakeRemote, user_home: Path
) -> None:
    remote = make_remote()
    subscribe(remote.url, "--add", "starship", "--add", "fish")
    as_json(["apply", "--yes"])
    git(remote.work, "rm", "-q", ".untaped/dotfiles/starship.yml")
    publish(remote, {}, "drop starship")
    as_json(["apply", "--dry-run"])  # fetch
    assert states(["starship"]) == {"~/.config/starship.toml": "orphan"}
    # its policy left with its file, so nothing but this machine's choice says sync
    rows = {r["entry"]: r["action"] for r in as_json(["apply", "--yes"])}
    assert rows["~/.config/starship.toml"] == "skipped"
    rows = {r["entry"]: r["action"] for r in as_json(["apply", "dotfiles/starship", "--yes"])}
    assert rows["~/.config/starship.toml"] == "deleted"
    assert not (user_home / ".config/starship.toml").exists()
    shown = run(["show", "starship", "--format", "json"])
    assert shown.exit_code == 1 and "no longer has package" in shown.stderr
    assert json_rows(shown)[0]["policy"] is None
    no_item = run(["remove", "starship/config", "--yes"])
    assert no_item.exit_code == 1 and "remove dotfiles/starship" in no_item.stderr
    assert run(["add", "starship"]).exit_code == 2
    assert run(["remove", "dotfiles/starship", "--yes"]).exit_code == 0
    assert "starship" not in {r["name"] for r in as_json(["show"])}


_CHECKED = """\
version: 1
items:
  config:
    files:
      - {path: starship.toml, target: ~/.config/starship.toml, mode: copy}
    steps:
      - name: placed
        check: {path: ~/.config/starship.toml}
        fix: place the file
"""


def test_what_a_package_that_left_its_source_placed_names_the_remove_that_takes_it_back(
    make_remote: MakeRemote, user_home: Path
) -> None:
    remote = make_remote(packages={"starship": _CHECKED})
    subscribe(remote.url, "--add", "starship")
    as_json(["apply", "--yes"])
    git(remote.work, "rm", "-q", ".untaped/dotfiles/starship.yml")
    publish(remote, {}, "drop starship")
    result = run(["apply", "--yes", "--format", "json"])
    assert result.exit_code == 3, result.output
    details = {r["kind"]: (r["action"], r["detail"]) for r in json_rows(result)}
    remove = "run `untaped dotfiles remove dotfiles/starship`"
    assert details == {
        "file": ("skipped", f"the source no longer has it; to take it back, {remove}"),
        "step": ("skipped", f"the source no longer has it; to forget it, {remove}"),
    }
    assert run(["remove", "dotfiles/starship", "--yes"]).exit_code == 0  # as the rows say
    assert not (user_home / ".config/starship.toml").exists()


def test_a_package_and_its_item_together_place_each_path_once(
    make_remote: MakeRemote, tmp_path: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship")
    [row] = as_json(["apply", "starship", "starship/config", "--yes"])
    assert row["action"] == "created" and row["detail"] == ""
    assert not (tmp_path / "kept").exists()


def test_two_packages_on_one_target_place_neither(
    make_remote: MakeRemote, make_folder: MakeFolder, user_home: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship")
    subscribe(str(make_folder("work", packages={"prompt": _SHARED}, files={"a.txt": "a\n"})))
    as_json(["add", "prompt"])
    for selected in (["work/prompt"], []):
        result = run(["apply", *selected, "--yes", "--format", "json"])
        assert result.exit_code == 1
        assert "is placed by dotfiles/starship and work/prompt" in result.stderr
        assert not (user_home / ".config/starship.toml").exists()


def test_a_second_package_on_a_placed_target_leaves_the_file(
    make_remote: MakeRemote, make_folder: MakeFolder, user_home: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship")
    as_json(["apply", "--yes"])
    subscribe(str(make_folder("work", packages={"prompt": _SHARED}, files={"a.txt": "a\n"})))
    as_json(["add", "prompt"])
    status = run(["status", "--format", "json"])
    assert "orphan" not in {r["state"] for r in json_rows(status)}
    result = run(["apply", "--yes", "--format", "json"])
    assert result.exit_code == 1
    assert "is placed by dotfiles/starship and work/prompt" in result.stderr
    assert (user_home / ".config/starship.toml").read_text() == FILES["starship.toml"]


def test_a_dry_run_reads_a_source_with_no_clone_and_clones_nothing(
    make_remote: MakeRemote, tmp_path: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship", "--add", "fish")
    shutil.rmtree(tmp_path / "clones" / "dotfiles")
    result = run(["apply", "--dry-run", "--format", "json"])
    assert result.exit_code == 0, result.output
    assert {r["action"] for r in json_rows(result)} == {"planned"}
    assert not (tmp_path / "clones" / "dotfiles").exists()
    assert "lost its clone" in run(["status"]).stderr


def test_a_source_that_becomes_a_folder_relinks_and_lets_its_clone_go(
    make_remote: MakeRemote, user_home: Path, tmp_path: Path
) -> None:
    remote = make_remote()
    subscribe(remote.url, "--add", "fish")
    as_json(["apply", "--yes"])
    folder = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(remote.path), str(folder))
    ran = installed().cli(
        [
            "config",
            "set",
            "dotfiles.sources.dotfiles",
            f'{{"path": "{folder}", "packages": {{"fish": {{}}}}}}',
        ]
    )
    assert int(ran.exit) == 0, ran.stderr
    assert set(states().values()) == {"behind"}
    as_json(["apply", "--yes"])
    assert os.readlink(user_home / ".config/fish/config.fish") == str(folder / "fish/config.fish")
    assert not (tmp_path / "clones" / "dotfiles").exists()


def test_a_source_that_becomes_a_folder_keeps_an_old_clone_that_has_local_changes(
    make_remote: MakeRemote, user_home: Path, tmp_path: Path
) -> None:
    remote = make_remote()
    subscribe(remote.url, "--add", "fish")
    as_json(["apply", "--yes"])
    (user_home / ".config/fish/config.fish").write_text("my local edit\n")  # into the clone
    folder = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(remote.path), str(folder))
    ran = installed().cli(
        [
            "config",
            "set",
            "dotfiles.sources.dotfiles",
            f'{{"path": "{folder}", "packages": {{"fish": {{}}}}}}',
        ]
    )
    assert int(ran.exit) == 0, ran.stderr
    result = run(["apply", "--yes", "--format", "json"])
    assert result.exit_code == 1, result.output
    assert "has local changes, so it stays where it is" in result.stderr
    assert os.readlink(user_home / ".config/fish/config.fish") == str(folder / "fish/config.fish")
    assert (tmp_path / "clones/dotfiles/fish/config.fish").read_text() == "my local edit\n"


def test_a_source_whose_folder_is_its_old_clone_keeps_it(
    make_remote: MakeRemote, user_home: Path, tmp_path: Path
) -> None:
    subscribe(make_remote().url, "--add", "starship")
    as_json(["apply", "--yes"])
    clone = tmp_path / "clones" / "dotfiles"
    ran = installed().cli(
        [
            "config",
            "set",
            "dotfiles.sources.dotfiles",
            f'{{"path": "{clone}", "packages": {{"starship": {{}}}}}}',
        ]
    )
    assert int(ran.exit) == 0, ran.stderr
    (clone / "notes.txt").write_text("mine\n")
    as_json(["apply", "--yes"])
    assert (clone / "notes.txt").read_text() == "mine\n"
    assert (clone / ".untaped/dotfiles/starship.yml").is_file()
    assert set(states().values()) == {"applied"}


def test_unsetting_an_input_leaves_what_it_placed(make_remote: MakeRemote, user_home: Path) -> None:
    subscribe(make_remote().url, "--add", "git")
    setting = "dotfiles.sources.dotfiles.packages.git.inputs.git_profile"
    assert int(installed().cli(["config", "set", setting, "work"]).exit) == 0
    as_json(["apply", "--yes"])
    assert int(installed().cli(["config", "unset", setting]).exit) == 0
    assert "~/.config/git/work.inc" not in states()
    as_json(["apply", "--yes"])
    assert (user_home / ".config/git/work.inc").is_symlink()


def test_an_item_left_out_after_it_was_placed_stays_as_it_is(
    make_remote: MakeRemote, user_home: Path
) -> None:
    subscribe(make_remote().url, "--add", "claude")
    as_json(["apply", "--yes"])
    ran = installed().cli(["config", "set", "dotfiles.tags", '["claude-plugin-dev"]'])
    assert int(ran.exit) == 0, ran.stderr
    assert states()["~/.claude/settings.json"] == "excluded"
    assert states(["--excluded"])["~/.claude/settings.json"] == "excluded"
    rows = {r["entry"]: r["action"] for r in as_json(["apply", "--yes"])}
    assert rows["~/.claude/settings.json"] == "skipped"
    assert (user_home / ".claude/settings.json").is_file()
    [shown] = as_json(["show", "claude/settings"])
    [item] = shown["items"]  # type: ignore[misc]
    assert [f["state"] for f in item["files"]] == ["excluded"]
