"""``config set`` and ``config unset`` of a key placing a ``Dir``: a warning when files stay behind.

The write still succeeds; the old folder keeps its files and what was made
there keeps pointing at it, so the write says which folder and names
``untaped doctor``. A folder that holds nothing, or a write that leaves the
folder where it was, adds no line.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel

from core_test_support.commands.support import make_plugin
from untaped.runtime.bootstrap import build_root_app
from untaped.runtime.settings import get_settings
from untaped.sdk import key
from untaped.sdk.storage import Dir
from untaped.sdk.testing import CliResult, invoke_cli, plugin_candidate
from untaped.sdk.words import shown_path

pytestmark = pytest.mark.usefixtures("_isolated_config")


class AcmeSettings(BaseModel):
    """Where acme keeps its data, and what it greets with."""

    data_dir: Path | None = None
    greeting: str = "hello"


def _untaped(*args: str) -> CliResult:
    get_settings.cache_clear()
    acme = make_plugin("acme", settings=AcmeSettings, data=Dir(at=key(AcmeSettings).data_dir))
    root = build_root_app(candidates=[plugin_candidate(acme)])
    return invoke_cli(root.meta, list(args))


def _default(config: Path) -> Path:
    return config.parent / "plugins" / "acme" / "data"


def _filled(folder: Path) -> Path:
    folder.mkdir(parents=True)
    (folder / "made-here").write_text("x", encoding="utf-8")
    return folder


def _warning(old: Path, new: Path) -> str:
    return (
        f"{shown_path(old)} still holds files of acme.data: acme.data_dir now names "
        f"{shown_path(new)}, nothing was moved, and what was made in the old folder keeps "
        "pointing at it; run `untaped doctor` next"
    )


def test_setting_it_away_from_a_folder_holding_files_warns(
    _isolated_config: Path, tmp_path: Path
) -> None:
    old = _filled(_default(_isolated_config))
    result = _untaped("config", "set", "acme.data_dir", str(tmp_path / "elsewhere"))
    assert result.exit_code == 0, result.output
    assert _warning(old, tmp_path / "elsewhere") in " ".join(result.stderr.split())
    assert "set acme.data_dir in profile default" in result.stderr


def test_unsetting_it_away_from_a_folder_holding_files_warns(
    _isolated_config: Path, tmp_path: Path
) -> None:
    old = _filled(tmp_path / "mine")
    assert _untaped("config", "set", "acme.data_dir", str(old)).exit_code == 0
    result = _untaped("config", "unset", "acme.data_dir")
    assert result.exit_code == 0, result.output
    assert _warning(old, _default(_isolated_config)) in " ".join(result.stderr.split())


def test_an_empty_or_missing_folder_adds_no_line(_isolated_config: Path, tmp_path: Path) -> None:
    result = _untaped("config", "set", "acme.data_dir", str(tmp_path / "a"))
    assert result.exit_code == 0, result.output
    (tmp_path / "a").mkdir()
    again = _untaped("config", "set", "acme.data_dir", str(tmp_path / "b"))
    assert "still holds files" not in result.stderr + again.stderr


def test_a_write_leaving_the_folder_where_it_was_adds_no_line(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _filled(_default(_isolated_config))
    monkeypatch.setenv("UNTAPED_ACME__DATA_DIR", str(tmp_path / "pinned"))
    _filled(tmp_path / "pinned")
    result = _untaped("config", "set", "acme.data_dir", str(tmp_path / "elsewhere"))
    assert result.exit_code == 0, result.output
    assert "still holds files" not in result.stderr  # the variable still places it


def test_another_key_and_a_dry_run_add_no_line(_isolated_config: Path, tmp_path: Path) -> None:
    _filled(_default(_isolated_config))
    other = _untaped("config", "set", "acme.greeting", "hi")
    dry = _untaped("config", "set", "acme.data_dir", str(tmp_path / "x"), "--dry-run")
    assert other.exit_code == 0 and dry.exit_code == 0, other.output + dry.output
    assert "still holds files" not in other.stderr + dry.stderr
