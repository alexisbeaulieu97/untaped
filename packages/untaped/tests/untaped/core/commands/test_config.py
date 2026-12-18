"""Tests for the root ``untaped config …`` command group.

Root resolution is direct, not delegated per tool: a fully qualified
``section.key`` selects its schema by ``section``. SDK roots win first,
state-managed fields are rejected per the section's own ``state``,
and bare keys are NEVER implicitly expanded to a plugin section.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from core_test_support.commands.support import (
    GithubProfile,
    KiteProfile,
    WizProfile,
    config_root,
    make_plugin,
    write_config,
)
from untaped.runtime.config_file import read_config_dict
from untaped.runtime.config_read import FORMAT_VERSION
from untaped.runtime.settings import get_settings
from untaped.sdk.storage._fs import write_lock_path
from untaped.sdk.testing import CliInvoker

pytestmark = pytest.mark.usefixtures("_isolated_config")


def _config_app() -> object:
    github = make_plugin("github", settings=GithubProfile)
    kite = make_plugin("kite", settings=KiteProfile)
    return config_root(github, kite)


# ── fully-qualified keys ─────────────────────────────────────────────────────


def test_set_fully_qualified_key_writes_section(
    _isolated_config: Path,
) -> None:
    app = _config_app()
    result = CliInvoker().invoke(app, ["set", "github.token", "ghp_x"])  # type: ignore[arg-type]
    assert result.exit_code == 0, result.output
    assert "set github.token in profile default" in result.output
    assert read_config_dict(_isolated_config)["github"]["token"] == "ghp_x"


def test_get_fully_qualified_key_reads_section(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\nkite:\n  base_url: https://j\n")
    get_settings.cache_clear()
    app = _config_app()
    result = CliInvoker().invoke(app, ["get", "kite.base_url"])  # type: ignore[arg-type]
    assert result.exit_code == 0, result.output
    assert "https://j" in result.stdout


def test_list_raw_is_the_key_stream_of_every_composed_section(_isolated_config: Path) -> None:
    """Raw list output is the stable key stream when columns are omitted."""
    app = _config_app()
    result = CliInvoker().invoke(app, ["list", "--format", "raw"])  # type: ignore[arg-type]
    assert result.exit_code == 0, result.output
    keys = set(result.stdout.splitlines())
    assert {"github.token", "github.base_url", "kite.base_url", "untaped.skills.updates"} <= keys
    assert "https://api.github.com" not in keys


def test_list_all_profiles_raw_is_empty_without_profiles(_isolated_config: Path) -> None:
    """The raw all-profiles stream has no rows before a profile is created."""
    app = _config_app()
    result = CliInvoker().invoke(
        app,
        ["list", "--all-profiles", "--format", "raw"],  # type: ignore[arg-type]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == ""


def test_unset_fully_qualified_key_removes_value(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\ngithub:\n  mode: on\n")
    get_settings.cache_clear()
    app = _config_app()
    result = CliInvoker().invoke(app, ["unset", "github.mode"])  # type: ignore[arg-type]
    assert result.exit_code == 0, result.output
    assert "unset github.mode" in result.output
    assert "github" not in read_config_dict(_isolated_config)


# ── core's keys ────────────────────────────────────────────────────────────


def test_core_s_key_resolves_to_core_settings(_isolated_config: Path) -> None:
    app = _config_app()
    result = CliInvoker().invoke(app, ["set", "untaped.http.timeout_seconds", "5"])  # type: ignore[arg-type]
    assert result.exit_code == 0, result.output
    assert "set untaped.http.timeout_seconds in profile default" in result.output
    data = read_config_dict(_isolated_config)
    assert data["untaped"]["http"] == {"timeout_seconds": 5.0}
    assert "http" not in data.get("github", {})


# ── NO bare-key implicit expansion ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        # ``token`` must NOT resolve to ``github.token`` at the root.
        (["set", "token", "ghp_x"], "token"),
        (["get", "bogus"], "bogus"),
        (["get", "nope.key"], "nope.key"),
    ],
    ids=["bare-plugin-key", "bare-unknown-key", "unknown-section"],
)
def test_unresolvable_key_is_rejected(_isolated_config: Path, argv: list[str], named: str) -> None:
    result = CliInvoker().invoke(_config_app(), argv)  # type: ignore[arg-type]
    assert result.exit_code != 0
    assert named in result.output
    assert not _isolated_config.exists()


# ── repair path (failure isolation) ──────────────────────────────────────────


@pytest.mark.parametrize(
    "argv", [["set", "wiz.token", "abc"], ["get", "wiz.token"], ["unset", "wiz.token"]]
)
def test_a_credential_s_name_says_it_is_not_a_setting_and_how_to_store_it(
    _isolated_config: Path, argv: list[str]
) -> None:
    """Doctor and the override variable call the token ``wiz.token``; ``config`` holds none."""
    app = config_root(make_plugin("wiz", settings=WizProfile))

    result = CliInvoker().invoke(app, argv)

    assert result.exit_code == 1, result.output
    said = " ".join(result.stderr.split())
    assert "error: wiz.token is not a setting: the wiz token is never kept in config.yml" in said
    assert "hint: run `untaped auth login wiz` to store it" in said
    assert "known:" not in said
    assert not _isolated_config.exists()


def test_a_credential_s_login_hint_carries_the_run_s_profile(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  prod: {}\n")
    app = config_root(make_plugin("wiz", settings=WizProfile))

    result = CliInvoker().invoke(app, ["set", "wiz.token", "abc", "--profile", "prod"])

    assert result.exit_code == 1, result.output
    assert "run `untaped --profile prod auth login wiz` to store it" in " ".join(
        result.stderr.split()
    )


def test_a_setting_named_like_a_credential_is_still_a_setting(_isolated_config: Path) -> None:
    """A plugin whose settings hold ``token`` keeps its key."""
    result = CliInvoker().invoke(_config_app(), ["set", "github.token", "ghp_x"])  # type: ignore[arg-type]

    assert result.exit_code == 0, result.output


def test_set_repairing_invalid_value_succeeds(_isolated_config: Path) -> None:
    """A schema-rejected value is fixable via ``config set`` on the same key."""
    write_config(
        _isolated_config,
        "format_version: 2\nkite:\n  timeout: not-a-number\n",
    )
    get_settings.cache_clear()
    app = _config_app()
    result = CliInvoker().invoke(app, ["set", "kite.timeout", "12"])  # type: ignore[arg-type]
    assert result.exit_code == 0, result.output
    assert read_config_dict(_isolated_config)["kite"]["timeout"] == 12


def test_list_all_profiles_shows_each_profile(_isolated_config: Path) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\ngithub:\n  base_url: https://d\n"
        "profiles:\n  prod:\n    github:\n      base_url: https://p\n",
    )
    get_settings.cache_clear()
    app = _config_app()
    result = CliInvoker().invoke(
        app,  # type: ignore[arg-type]
        ["list", "--all-profiles", "--format", "raw", "--columns", "profile"],
    )
    assert result.exit_code == 0, result.output
    assert sorted(result.stdout.splitlines()) == ["default", "prod"]


def test_edit_without_editor_is_a_clean_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    app = _config_app()
    result = CliInvoker().invoke(app, ["edit"])  # type: ignore[arg-type]
    assert result.exit_code == 4  # no editor configured: the environment
    assert "VISUAL" in result.output or "EDITOR" in result.output


def _scripted_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | bytes | None, *, code: str = ""
) -> None:
    """Point $VISUAL at an editor that runs ``code`` on ``p`` then writes ``content``."""
    import shlex
    import sys
    import tempfile

    # Edited copies kept after a failed save land in tmp_path, not /tmp.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    script = tmp_path / "config editor.py"
    data = content.encode() if isinstance(content, str) else content
    save = "" if data is None else f"p.write_bytes({data!r})\n"
    script.write_text(f"import pathlib, sys\np = pathlib.Path(sys.argv[-1])\n{code}\n{save}")
    monkeypatch.setenv("VISUAL", shlex.join([sys.executable, str(script)]))


@pytest.mark.parametrize(
    "content", ["[invalid", "format_version: 2\nkite: {timeout: not-a-number}"]
)
def test_config_edit_rejects_an_invalid_edit_and_keeps_the_config(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    original = "# mine\nformat_version: 2\nkite: {timeout: 5}\n"
    write_config(_isolated_config, original)
    _scripted_editor(tmp_path, monkeypatch, content)
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 1, result.output
    assert _isolated_config.read_text() == original
    assert "saved and validated" not in result.output
    kept = Path(result.stderr.split("your edits are in ")[1].split()[0])
    assert kept.read_text() == content


def test_config_edit_says_the_edit_is_invalid_not_the_untouched_config(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\nkite: {timeout: 5}\n")
    _scripted_editor(tmp_path, monkeypatch, "format_version: 2\nkite: {timeout: lots}\n")

    result = CliInvoker().invoke(_config_app(), ["edit"])

    assert result.exit_code == 1, result.output
    first, second = result.stderr.strip().splitlines()[:2]
    assert first.startswith("error: the edit is invalid: kite.timeout: ")
    assert str(_isolated_config) not in first
    assert second.startswith("config left unchanged; your edits are in ")


def test_config_edit_names_the_variable_when_that_is_what_is_invalid(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    monkeypatch.setenv("UNTAPED_KITE__TIMEOUT", "lots")
    _scripted_editor(tmp_path, monkeypatch, "format_version: 2\nkite: {base_url: https://j}\n")

    result = CliInvoker().invoke(_config_app(), ["edit"])

    assert result.exit_code == 1, result.output
    assert "invalid value in environment variable UNTAPED_KITE__TIMEOUT" in result.stderr
    assert "the edit is invalid" not in result.stderr


def test_config_edit_never_opens_a_newer_config(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = f"format_version: {FORMAT_VERSION + 1}\nprofiles: {{}}\n"
    write_config(_isolated_config, original)
    marker = tmp_path / "editor-ran"
    _scripted_editor(
        tmp_path, monkeypatch, "format_version: 2\n", code=f"pathlib.Path({str(marker)!r}).touch()"
    )
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 4, result.output
    assert f"written by a newer untaped (format {FORMAT_VERSION + 1}" in result.stderr
    assert _isolated_config.read_text() == original
    assert not marker.exists()


def test_config_set_is_refused_beside_11x_shared_state(_isolated_config: Path) -> None:
    config = "format_version: 2\n"
    write_config(_isolated_config, config)
    state = _isolated_config.with_name("state.yml")
    state.write_text("github: {}\n")
    result = CliInvoker().invoke(_config_app(), ["set", "github.token", "x"])  # type: ignore[arg-type]
    assert result.exit_code == 4, result.output
    assert f"{state} was written by untaped 11.x" in " ".join(result.stderr.split())
    assert _isolated_config.read_text() == config
    assert state.read_text() == "github: {}\n"


def test_config_edit_still_opens_beside_11x_shared_state(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    _isolated_config.with_name("state.yml").write_text("github: {}\n")
    edited = "format_version: 2\nkite: {timeout: 5}\n"
    _scripted_editor(tmp_path, monkeypatch, edited)
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 0, result.output
    assert _isolated_config.read_text() == edited


def test_config_edit_repairs_an_invalid_stamp(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: true\n")
    repaired = f"format_version: {FORMAT_VERSION}\nprofiles: {{}}\n"
    _scripted_editor(tmp_path, monkeypatch, repaired)
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 0, result.output
    assert _isolated_config.read_text() == repaired


def test_config_edit_names_a_newer_draft_format(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    draft = f"format_version: {FORMAT_VERSION + 1}\nprofiles: {{}}\n"
    _scripted_editor(tmp_path, monkeypatch, draft)
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 1, result.output
    assert (
        f"format_version {FORMAT_VERSION + 1} is newer than this release supports "
        f"(format {FORMAT_VERSION})"
    ) in result.stderr
    assert "upgrade untaped" not in result.stderr
    assert _isolated_config.read_text() == "format_version: 2\n"
    kept = Path(result.stderr.split("your edits are in ")[1].split()[0])
    assert kept.read_text() == draft


def test_config_edit_opens_an_11x_config_and_saves_it_only_as_format_2(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eleven = "profiles:\n  default:\n    kite: {timeout: 5}\n"
    write_config(_isolated_config, eleven)
    _scripted_editor(tmp_path, monkeypatch, "kite: {timeout: 5}\n")
    refused = CliInvoker().invoke(_config_app(), ["edit"])
    assert refused.exit_code == 1, refused.output
    assert f"error: the edit is not format {FORMAT_VERSION}" in refused.stderr
    assert "11.x" not in refused.stderr
    assert f"hint: start it with `format_version: {FORMAT_VERSION}`" in refused.stderr
    assert _isolated_config.read_text() == eleven

    rewritten = f"format_version: {FORMAT_VERSION}\nkite: {{timeout: 5}}\n"
    _scripted_editor(tmp_path, monkeypatch, rewritten)
    saved = CliInvoker().invoke(_config_app(), ["edit"])
    assert saved.exit_code == 0, saved.output
    assert _isolated_config.read_text() == rewritten


def test_config_edit_saves_verbatim_owner_only_and_through_a_symlink(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "dotfiles" / "config.yml"
    real.parent.mkdir()
    real.write_text("format_version: 2\n")
    real.chmod(0o644)
    _isolated_config.unlink(missing_ok=True)
    _isolated_config.parent.mkdir(parents=True, exist_ok=True)
    _isolated_config.symlink_to(real)
    content = "# hand edited\nformat_version: 2\nkite: {timeout: 12}"
    _scripted_editor(tmp_path, monkeypatch, content)
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 0, result.output
    assert "saved and validated" in result.output
    assert _isolated_config.is_symlink()
    assert real.read_text() == content
    assert real.stat().st_mode & 0o777 == 0o600


def test_config_edit_invalid_edit_never_writes_the_config(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    pinned = tmp_path / "pinned.yml"
    os.link(_isolated_config, pinned)  # an atomic replace would break this hard link
    _scripted_editor(tmp_path, monkeypatch, "format_version: 2\nkite: {timeout: nope}")
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 1, result.output
    assert os.path.samefile(_isolated_config, pinned)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permissions")
def test_config_edit_keeps_the_draft_when_saving_fails(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "readonly" / "config.yml"
    real.parent.mkdir()
    real.write_text("format_version: 2\n")
    real.parent.chmod(0o555)
    _isolated_config.parent.mkdir(parents=True, exist_ok=True)
    _isolated_config.symlink_to(real)
    content = "format_version: 2\nkite: {timeout: 12}"
    _scripted_editor(tmp_path, monkeypatch, content)
    try:
        result = CliInvoker().invoke(_config_app(), ["edit"])
    finally:
        real.parent.chmod(0o755)
    assert result.exit_code == 4, result.output  # the save failed: the environment
    assert real.read_text() == "format_version: 2\n"
    kept = Path(result.stderr.split("your edits are in ")[1].split()[0])
    assert kept.read_text() == content


def test_config_edit_keeps_the_draft_when_it_is_not_utf8(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    _scripted_editor(tmp_path, monkeypatch, b"format_version: 2  # \xff\n")
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 1, result.output
    assert _isolated_config.read_text() == "format_version: 2\n"
    kept = Path(result.stderr.split("your edits are in ")[1].split()[0])
    assert kept.read_bytes() == b"format_version: 2  # \xff\n"


def test_config_edit_keeps_edits_saved_before_the_editor_failed(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    content = "# saved user edits\nformat_version: 2\n"
    _scripted_editor(tmp_path, monkeypatch, None, code=f"p.write_text({content!r})\nsys.exit(1)")
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 1, result.output
    assert "editor exited with status 1" in result.stderr
    assert _isolated_config.read_text() == "format_version: 2\n"
    kept = Path(result.stderr.split("your edits are in ")[1].split()[0])
    assert kept.read_text() == content
    assert kept.stat().st_mode & 0o777 == 0o600
    assert f"copy {kept} over {_isolated_config}" in result.stderr


def test_config_edit_drops_an_unchanged_copy_when_the_editor_fails(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    _scripted_editor(tmp_path, monkeypatch, None, code="sys.exit(1)")
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 1, result.output
    assert "editor exited with status 1" in result.stderr
    assert "your edits" not in result.stderr
    assert not list(tmp_path.glob("untaped-config-edit-*"))


def test_config_edit_keeps_crlf_line_endings(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated_config.write_bytes(b"format_version: 2\r\nkite: {timeout: 5}\r\n")
    _scripted_editor(
        tmp_path,
        monkeypatch,
        None,
        code="p.write_bytes(p.read_bytes().replace(b'timeout: 5', b'timeout: 12'))",
    )
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 0, result.output
    assert _isolated_config.read_bytes() == b"format_version: 2\r\nkite: {timeout: 12}\r\n"


def test_config_edit_without_changes_writes_nothing(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    pinned = tmp_path / "pinned.yml"
    os.link(_isolated_config, pinned)  # an atomic replace would break this hard link
    _scripted_editor(tmp_path, monkeypatch, None)
    result = CliInvoker().invoke(_config_app(), ["edit"])
    assert result.exit_code == 0, result.output
    assert "no changes" in result.stderr
    assert "saved" not in result.output
    assert os.path.samefile(_isolated_config, pinned)


def test_config_edit_saves_under_the_config_lock(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filelock import FileLock

    write_config(_isolated_config, "format_version: 2\n")
    monkeypatch.setenv("UNTAPED_CONFIG_LOCK_TIMEOUT", "0.05")
    _scripted_editor(tmp_path, monkeypatch, "format_version: 2\nkite: {timeout: 12}")
    held = FileLock(str(write_lock_path(_isolated_config)))
    held.acquire()
    try:
        result = CliInvoker().invoke(_config_app(), ["edit"])
    finally:
        held.release()
    assert result.exit_code == 5, result.output  # the lock is busy: retry later
    assert "could not acquire lock" in result.stderr
    assert _isolated_config.read_text() == "format_version: 2\n"


def test_set_preserves_comments_and_key_order(_isolated_config: Path) -> None:
    write_config(
        _isolated_config,
        "# hand edited\n"
        "format_version: 2\n"
        "# shared base\n"
        "kite:\n"
        "  timeout: 5  # seconds\n"
        "github:\n"
        "  token: keep  # rotate monthly\n",
    )
    app = _config_app()

    result = CliInvoker().invoke(app, ["set", "github.base_url", "https://ghe.example"])  # type: ignore[arg-type]

    assert result.exit_code == 0, result.output
    assert _isolated_config.read_text(encoding="utf-8") == (
        "# hand edited\n"
        "format_version: 2\n"
        "# shared base\n"
        "kite:\n"
        "  timeout: 5  # seconds\n"
        "github:\n"
        "  token: keep  # rotate monthly\n"
        "  base_url: https://ghe.example\n"
    )


# ── outcome records and --dry-run ────────────────────────────────────────────


def _json(result: object) -> object:
    return json.loads(result.stdout)  # type: ignore[attr-defined]


def test_set_emits_a_setting_outcome(_isolated_config: Path) -> None:
    app = _config_app()
    result = CliInvoker().invoke(app, ["set", "github.token", "ghp_x", "-f", "json"])  # type: ignore[arg-type]
    assert result.exit_code == 0, result.output
    assert _json(result) == {"key": "github.token", "profile": "default", "action": "updated"}
    assert "ghp_x" not in result.stdout


def test_set_dry_run_validates_without_writing(_isolated_config: Path) -> None:
    app = _config_app()
    result = CliInvoker().invoke(  # type: ignore[arg-type]
        app, ["set", "kite.timeout", "12", "--dry-run", "-f", "json"]
    )
    assert result.exit_code == 0, result.output
    assert _json(result) == {"key": "kite.timeout", "profile": "default", "action": "planned"}
    assert not _isolated_config.exists()

    invalid = CliInvoker().invoke(app, ["set", "kite.timeout", "soon", "--dry-run"])  # type: ignore[arg-type]
    assert invalid.exit_code == 2
    assert "invalid value for 'kite.timeout'" in invalid.stderr


def test_unset_emits_deleted_unchanged_and_planned(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\ngithub:\n  mode: 'on'\n")
    app = _config_app()

    def unset(*extra: str) -> object:
        result = CliInvoker().invoke(app, ["unset", "github.mode", "-f", "json", *extra])  # type: ignore[arg-type]
        assert result.exit_code == 0, result.output
        return _json(result)["action"]  # type: ignore[index]

    assert unset("--dry-run") == "planned"
    assert read_config_dict(_isolated_config)["github"] == {"mode": "on"}
    assert unset() == "deleted"
    assert unset() == "unchanged"
    assert unset("--dry-run") == "unchanged"
