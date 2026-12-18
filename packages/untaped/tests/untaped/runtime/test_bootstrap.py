"""Tests for the unified plugin composition root.

Discovery and validation happen before settings registration or app mounting;
the root also keeps invocation-scoped option and reset behavior.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

import pytest
from cyclopts import App
from pydantic import BaseModel, Field

from core_test_support.commands.support import make_plugin
from core_test_support.runtime.plugin_harness import make_candidate
from untaped.runtime import bootstrap, mount
from untaped.runtime.profile_resolver import flag_pick
from untaped.runtime.registry import PluginCandidate
from untaped.runtime.run import entered, start_run
from untaped.runtime.settings import get_settings, reset_config_registry
from untaped.sdk import Command, Group, Plugin, Positional
from untaped.sdk._app_context import app_context
from untaped.sdk._run import is_quiet, is_verbose
from untaped.sdk.errors import ConfigError
from untaped.sdk.testing import CliInvoker, plugin_candidate


class _ExtProfile(BaseModel):
    token: str = "default-token"


pytestmark = pytest.mark.usefixtures("fresh_composition")


class Who(Command[_ExtProfile]):
    """Print the picked profile's token."""

    def run(self) -> str:
        return self.settings.token


def _plugin(name: str) -> type[Plugin]:
    """Plugin ``name`` whose ``who`` prints its picked profile's token."""
    return make_plugin(name, settings=_ExtProfile, commands=(Who,))


def _ext_candidate(calls: list[str]) -> PluginCandidate:
    return make_candidate(_plugin("ext"), calls=calls)


def _write_config(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    get_settings.cache_clear()


def test_zero_plugin_root_lists_no_plugins() -> None:
    composition = bootstrap.compose_root(candidates=())
    assert [plugin.name for plugin in composition.plugins] == ["untaped"]
    assert composition.quarantine == ()

    root = bootstrap.build_root_app(candidates=())
    result = CliInvoker().invoke(root.meta, ["--help"])
    assert result.exit_code == 0, result.output
    assert "untaped" in result.stdout


def test_composition_is_the_last_composed_result() -> None:
    with pytest.raises(RuntimeError):
        bootstrap.composition()
    composed = bootstrap.compose_root(candidates=())
    assert bootstrap.composition() is composed


class _OtherProfile(BaseModel):
    other: int = 1


def test_a_composition_registers_only_its_own_settings_sections() -> None:
    """A plugin of a name an earlier composition used, with other settings, is no duplicate."""
    bootstrap.compose_root(candidates=[plugin_candidate(_plugin("shop"))])
    other = make_plugin("shop", settings=_OtherProfile)
    composed = bootstrap.compose_root(candidates=[plugin_candidate(other)])
    assert [plugin.name for plugin in composed.plugins] == ["untaped", "shop"]


def test_root_command_resolves_a_word_in_the_root_built_last() -> None:
    with pytest.raises(RuntimeError):
        bootstrap.root_command("doctor")
    bootstrap.build_root_app(candidates=[plugin_candidate(_plugin("ext"))])
    assert bootstrap.root_command("doctor") == "doctor"
    assert bootstrap.root_command("ext") == "ext"
    assert bootstrap.root_command("nope") is None


def test_a_kept_composition_brings_back_the_root_built_before_it() -> None:
    bootstrap.build_root_app(candidates=[plugin_candidate(_plugin("ext"))])
    with bootstrap.kept_composition():
        bootstrap.build_root_app(candidates=[plugin_candidate(_plugin("other"))])
        assert bootstrap.root_command("ext") is None
    assert bootstrap.root_command("ext") == "ext"


def test_version_resolves_unified_distribution_lazily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    looked_up: list[str] = []

    def fake_version(distribution: str) -> str:
        looked_up.append(distribution)
        return "9.8.7"

    monkeypatch.setattr(metadata, "version", fake_version)
    calls: list[str] = []
    root = bootstrap.build_root_app(candidates=[_ext_candidate(calls)])
    assert looked_up == []

    result = CliInvoker().invoke(root.meta, ["ext", "who"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "default-token"
    assert looked_up == []

    result = CliInvoker().invoke(root.meta, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "9.8.7\n"
    assert result.stderr == ""
    assert looked_up == ["untaped"]


class Shelf(Group):
    """Hold the ``who`` command one level down."""

    commands = (Who,)


@pytest.mark.parametrize(
    "words",
    [
        ["config", "edit"],  # a core leaf, declared
        ["config"],  # a core group
        ["ext"],  # a plugin
        ["ext", "who"],  # a plugin's leaf
        ["ext", "shelf"],  # a plugin's group
        ["ext", "shelf", "who"],  # a leaf in a plugin's group
    ],
)
def test_every_command_prints_untapeds_version(
    monkeypatch: pytest.MonkeyPatch, words: list[str]
) -> None:
    monkeypatch.setattr(metadata, "version", lambda distribution: f"{distribution} 9.8.7")
    plugin = make_plugin("ext", settings=_ExtProfile, commands=(Who, Shelf))
    root = bootstrap.build_root_app(candidates=[plugin_candidate(plugin)])
    result = CliInvoker().invoke(root.meta, [*words, "--version"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "untaped 9.8.7\n"


def test_missing_version_metadata_is_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(distribution: str) -> str:
        raise metadata.PackageNotFoundError(distribution)

    monkeypatch.setattr(metadata, "version", missing)
    root = bootstrap.build_root_app(candidates=())
    result = CliInvoker().invoke(root.meta, ["--version"])
    assert result.exit_code == 4, result.output  # config: the environment needs fixing
    assert "untaped" in result.stderr
    assert isinstance(result.exception, SystemExit)


def test_discovery_runs_before_settings_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    calls: list[str] = []
    candidate = make_candidate(_plugin("ext"), calls=calls)

    def fake_discover(**kwargs: object) -> tuple[PluginCandidate, ...]:
        events.append("discover")
        return (candidate,)

    real_register = bootstrap.register_profile_settings

    def spy_register(section: str, model: object, stability: object = None) -> None:
        events.append(f"register:{section}")
        real_register(section, model, stability)  # type: ignore[arg-type]

    monkeypatch.setattr(bootstrap, "discover_candidates", fake_discover)
    monkeypatch.setattr(bootstrap, "register_profile_settings", spy_register)
    root = bootstrap.build_root_app(candidates=None)

    assert "ext" in root
    assert events[0] == "discover"
    assert events.index("register:untaped") < events.index("register:ext")


def test_provider_settings_register_before_config_resolution(_isolated_config: Path) -> None:
    _write_config(_isolated_config, "format_version: 2\next:\n  token: SECRET\n")
    with pytest.raises(ConfigError):
        app_context().section("ext", _ExtProfile)

    calls: list[str] = []
    root = bootstrap.build_root_app(candidates=[_ext_candidate(calls)])
    assert calls == ["ext"]
    assert "ext" in root
    assert app_context().section("ext", _ExtProfile).token == "SECRET"
    assert get_settings().ext.token == "SECRET"  # type: ignore[attr-defined]

    result = CliInvoker().invoke(root.meta, ["ext", "who"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "SECRET"


def test_profile_option_resolves_in_any_position(_isolated_config: Path) -> None:
    _write_config(
        _isolated_config, "format_version: 2\nprofiles:\n  work:\n    ext:\n      token: WT\n"
    )
    calls: list[str] = []
    root = bootstrap.build_root_app(candidates=[_ext_candidate(calls)])
    for argv in (
        ["--profile", "work", "ext", "who"],
        ["ext", "--profile", "work", "who"],
        ["ext", "--profile=work", "who"],
        ["ext", "who", "--profile", "work"],
        ["--profile", "work", "--", "ext", "who"],
    ):
        result = CliInvoker().invoke(root.meta, argv)
        assert result.exit_code == 0, result.output
        assert result.stdout.strip() == "WT"
    assert flag_pick() == ()


@pytest.mark.parametrize(
    "argv",
    [
        ["--profile", "work,lab", "ext", "who"],
        ["--profile", "work", "--profile", "lab", "ext", "who"],
        ["ext", "--profile", "lab", "who"],  # stacked after UNTAPED_PROFILE=work
    ],
)
def test_profiles_stack_from_a_list_a_repeated_option_and_the_variable(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    _write_config(
        _isolated_config,
        "format_version: 2\nprofiles:\n  work:\n    ext:\n      token: WT\n"
        "  lab:\n    ext:\n      token: LT\n",
    )
    if "work" not in " ".join(argv):
        monkeypatch.setenv("UNTAPED_PROFILE", "work")
    root = bootstrap.build_root_app(candidates=[_ext_candidate([])])

    result = CliInvoker().invoke(root.meta, argv)

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "LT"  # the later pick wins

    _write_config(
        _isolated_config,
        "format_version: 2\nprofiles:\n  work:\n    ext:\n      token: WT\n  lab: {}\n",
    )
    stacked = CliInvoker().invoke(root.meta, argv)

    assert stacked.stdout.strip() == "WT"  # still read: ``lab`` stacks on ``work``


@pytest.mark.parametrize(
    ("value", "message"),
    [("work,default", "stacks `default`"), ("work,,lab", "invalid profile name ''")],
)
def test_a_malformed_profile_option_exits_2(
    _isolated_config: Path, value: str, message: str
) -> None:
    root = bootstrap.build_root_app(candidates=[_ext_candidate([])])

    result = CliInvoker().invoke(root.meta, ["--profile", value, "ext", "who"])

    assert result.exit_code == 2
    assert message in result.stderr


def test_an_unknown_picked_profile_exits_1_naming_the_known(_isolated_config: Path) -> None:
    """A name that does not exist, as ``profile show NAME`` says it."""
    _write_config(_isolated_config, "format_version: 2\nprofiles:\n  work: {}\n")
    root = bootstrap.build_root_app(candidates=[_ext_candidate([])])

    result = CliInvoker().invoke(root.meta, ["--profile", "wrok", "ext", "who"])

    assert result.exit_code == 1, result.output
    assert "profile not found: 'wrok'; did you mean 'work'? known: default, work" in result.stderr


@pytest.mark.parametrize(
    ("value", "details", "category", "code"),
    [
        ("wrok", {"known": ["default", "work"]}, "not_found", 1),
        ("a b", {}, "usage", 2),
    ],
)
def test_a_refused_pick_is_a_json_failure_line(
    _isolated_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    details: object,
    category: str,
    code: int,
) -> None:
    _write_config(_isolated_config, "format_version: 2\nprofiles:\n  work: {}\n")
    monkeypatch.setenv("UNTAPED_DIAGNOSTICS", "json")
    root = bootstrap.build_root_app(candidates=[_ext_candidate([])])

    result = CliInvoker().invoke(root.meta, ["--profile", value, "ext", "who"])

    (line,) = [json.loads(text) for text in result.stderr.splitlines()]
    assert (line["category"], result.exit_code) == (category, code)
    assert line.get("details") == details


@pytest.mark.parametrize(
    "argv",
    [
        ["-q", "--profile", "work", "ext", "grp", "who"],
        ["ext", "-q", "--profile", "work", "grp", "who"],
        ["ext", "grp", "--quiet", "--profile", "work", "who"],
        ["ext", "--profile", "work", "grp", "who", "-q"],
    ],
)
def test_root_options_apply_between_nested_command_names(
    _isolated_config: Path, argv: list[str]
) -> None:
    _write_config(
        _isolated_config, "format_version: 2\nprofiles:\n  work:\n    ext:\n      token: WT\n"
    )

    class Who(Command[_ExtProfile]):
        """Print the token and whether the run is quiet."""

        def run(self) -> str:
            return f"{self.settings.token} quiet={is_quiet()}"

    class GrpGroup(Group):
        """A nested group."""

        commands = (Who,)

    ext = make_plugin("ext", settings=_ExtProfile, commands=(GrpGroup,))
    root = bootstrap.build_root_app(candidates=[make_candidate(ext)])

    result = CliInvoker().invoke(root.meta, argv)

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "WT quiet=True"
    assert flag_pick() == ()
    assert not is_quiet()


def test_profile_value_may_equal_a_command_name(_isolated_config: Path) -> None:
    _write_config(
        _isolated_config, "format_version: 2\nprofiles:\n  ext:\n    ext:\n      token: EXT\n"
    )
    root = bootstrap.build_root_app(candidates=[_ext_candidate([])])
    for argv in (
        ["--profile", "ext", "ext", "who"],
        ["ext", "--profile", "ext", "who"],
        ["ext", "who", "--profile=ext"],
    ):
        result = CliInvoker().invoke(root.meta, argv)
        assert result.exit_code == 0, result.output
        assert result.stdout.strip() == "EXT"


def test_root_options_after_end_of_options_reach_the_command(
    _isolated_config: Path,
) -> None:
    class Run(Command):
        """Echo the word and the run's profile pick."""

        cmd: Positional[str] = Field(description="The word.")

        def run(self) -> str:
            return f"{self.cmd} profile={flag_pick()}"

    ext = make_plugin("ext", settings=_ExtProfile, commands=(Run,))
    root = bootstrap.build_root_app(candidates=[make_candidate(ext)])

    result = CliInvoker().invoke(root.meta, ["ext", "run", "--", "--profile"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "--profile profile=()"

    # Extra positionals after ``--`` are a usage error, never a root option.
    result = CliInvoker().invoke(root.meta, ["ext", "run", "--", "echo", "--profile", "x"])
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert "expects a value" not in result.stderr


def test_root_options_reset_after_invocation(_isolated_config: Path) -> None:
    _write_config(
        _isolated_config, "format_version: 2\nprofiles:\n  work:\n    ext:\n      token: WT\n"
    )
    env_before = os.environ.get("UNTAPED_PROFILE")
    calls: list[str] = []
    root = bootstrap.build_root_app(candidates=[_ext_candidate(calls)])

    result = CliInvoker().invoke(root.meta, ["--verbose", "ext", "who"])
    assert result.exit_code == 0, result.output
    assert not is_verbose()
    assert not is_quiet()

    result = CliInvoker().invoke(root.meta, ["ext", "who", "--quiet"])
    assert result.exit_code == 0, result.output
    assert not is_verbose()
    assert not is_quiet()

    result = CliInvoker().invoke(root.meta, ["--profile", "work", "ext", "who"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "WT"
    assert flag_pick() == ()
    assert os.environ.get("UNTAPED_PROFILE") == env_before


def test_a_root_invocation_in_a_run_does_not_inherit_its_pick(_isolated_config: Path) -> None:
    _write_config(
        _isolated_config, "format_version: 2\nprofiles:\n  work:\n    ext:\n      token: WT\n"
    )
    root = bootstrap.build_root_app(candidates=[_ext_candidate([])])
    with entered(start_run(profiles="work")):
        bare = CliInvoker().invoke(root.meta, ["ext", "who"])
        picked = CliInvoker().invoke(root.meta, ["--profile", "work", "ext", "who"])
        assert flag_pick() == ("work",)
    assert bare.exit_code == 0, bare.output
    assert bare.stdout.strip() == "default-token"  # it starts its own run
    assert picked.stdout.strip() == "WT"


@pytest.mark.parametrize(
    "argv",
    [
        ["-v", "-q", "ext", "who"],
        ["--quiet", "ext", "who", "--verbose"],
        ["ext", "who", "-q", "-v"],
    ],
)
def test_verbose_and_quiet_together_is_a_usage_error(
    _isolated_config: Path, argv: list[str]
) -> None:
    calls: list[str] = []
    root = bootstrap.build_root_app(candidates=[_ext_candidate(calls)])

    result = CliInvoker().invoke(root.meta, argv)

    assert result.exit_code == 2
    assert "--verbose and --quiet cannot be combined" in result.stderr
    assert result.stdout == ""
    assert not is_verbose()
    assert not is_quiet()


def test_root_help_lists_root_options_and_completion() -> None:
    root = bootstrap.build_root_app(candidates=())
    result = CliInvoker().invoke(root.meta, ["--help"])
    assert result.exit_code == 0, result.output
    for flag in ("--profile", "--verbose", "--quiet", "--install-completion"):
        assert flag in result.stdout


def test_install_completion_help_says_what_it_writes_and_when_to_rerun_it() -> None:
    root = bootstrap.build_root_app(candidates=())
    result = CliInvoker().invoke(root.meta, ["--install-completion", "--help"])
    assert result.exit_code == 0, result.output
    said = " ".join(result.stdout.split())
    assert "~/.bashrc" in said
    assert "~/.zshrc" in said
    assert "run it again after an upgrade" in said


def test_bootstrap_has_no_standalone_composition_imports() -> None:
    runtime_dir = Path(bootstrap.__file__).resolve().parent
    for path in (runtime_dir / "bootstrap.py", runtime_dir.parent / "__main__.py"):
        filename = path.name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {"untaped.run", "untaped.tool"}, filename
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in {"untaped.run", "untaped.tool"}, filename
            elif isinstance(node, ast.Name):
                assert node.id not in {
                    "ToolSpec",
                    "register_tool",
                    "build_tool_app",
                    "run_tool",
                }, filename


def test_quarantined_providers_warn_and_the_root_boots(
    capsys: pytest.CaptureFixture[str],
) -> None:
    good = make_candidate(_plugin("good"))
    # Two providers claiming one name are both quarantined.
    rivals = [
        make_candidate(_plugin("rival"), distribution)
        for distribution in ("example-dist", "acme-dist")
    ]
    # A first-party-style provider gets no special treatment when it raises.
    raising = make_candidate(
        _plugin("arc"), "untaped", error=ImportError("settings module is broken")
    )
    candidates = [good, *rivals, raising]

    composition = bootstrap.compose_root(candidates=candidates)
    assert [cap.name for cap in composition.plugins] == ["untaped", "good"]
    assert [(r.name, r.distribution, r.reason) for r in composition.quarantine] == [
        ("arc", "untaped", "import-failed"),
        ("rival", "acme-dist", "duplicate-name"),
        ("rival", "example-dist", "duplicate-name"),
    ]
    with pytest.raises(ConfigError):
        app_context().section("rival", _ExtProfile)
    assert capsys.readouterr().err == ""  # composing warns about nothing; the root does

    root = bootstrap.build_root_app(candidates=candidates)
    assert "good" in root
    assert not root["arc"].show and not root["rival"].show  # disabled stand-ins
    result = CliInvoker().invoke(root.meta, ["good", "who"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "default-token"
    assert "'arc' from 'untaped' quarantined [import-failed]" in result.stderr
    assert (
        "'rival' from 'acme-dist' quarantined [duplicate-name]: duplicate plugin "
        "name: 'rival' (claimed by 'acme-dist', 'example-dist')"
    ) in result.stderr


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        (["config", "list", "--format", "json"], {}),
        (["config", "list", "-f", "pipe"], {}),
        (["config", "list"], {"UNTAPED_FORMAT": "json"}),
    ],
)
def test_quarantine_warning_follows_the_requested_format(
    _isolated_config: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    env: dict[str, str],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    broken = PluginCandidate(distribution="broken-dist", name="broken", target=lambda: None)
    with pytest.raises(SystemExit) as exit_info:
        bootstrap.run_root(argv, candidates=(broken,))
    assert exit_info.value.code in (0, None)
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [line["level"] for line in lines] == ["warning"]
    assert "'broken-dist' quarantined" in lines[0]["message"]


def test_quarantine_warning_is_text_without_a_structured_format(
    _isolated_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = PluginCandidate(distribution="broken-dist", name="broken", target=lambda: None)
    with pytest.raises(SystemExit):
        bootstrap.run_root(["config", "list"], candidates=(broken,))
    assert capsys.readouterr().err.startswith(
        "warning: plugin 'broken' from 'broken-dist' quarantined"
    )


def test_each_quarantined_plugin_warns_once_by_name(
    broken_first_party_candidates: Callable[[], tuple[PluginCandidate, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        bootstrap.run_root(["--version"], candidates=broken_first_party_candidates())
    assert exit_info.value.code in (0, None)
    assert capsys.readouterr().err.splitlines() == [
        f"warning: plugin {name!r} from 'untaped' quarantined [malformed-entry-point]: "
        f"could not resolve entry point 'untaped_missing_{name}:p' of distribution 'untaped': "
        f"No module named 'untaped_missing_{name}'"
        for name in ("arc", "kite")
    ]


def test_reset_restores_composed_state(_isolated_config: Path) -> None:
    calls: list[str] = []
    bootstrap.build_root_app(candidates=[_ext_candidate(calls)])
    assert app_context().section("ext", _ExtProfile).token == "default-token"

    reset_config_registry()
    get_settings.cache_clear()
    with pytest.raises(ConfigError):
        app_context().section("ext", _ExtProfile)

    bootstrap.reset()
    assert app_context().section("ext", _ExtProfile).token == "default-token"


def test_module_entrypoint_help() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "untaped", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "untaped" in proc.stdout


def test_installed_wheel_reports_version_and_help(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for the installed-wheel smoke test")
    package = Path(__file__).resolve().parents[3]
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    built = subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(dist_dir)],
        cwd=package,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert built.returncode == 0, built.stderr
    wheels = sorted(dist_dir.glob("untaped-*-py3-none-any.whl"))
    assert len(wheels) == 1
    expected_version = tomllib.loads((package / "pyproject.toml").read_text())["project"]["version"]
    assert wheels[0].name == f"untaped-{expected_version}-py3-none-any.whl"

    venv_dir = tmp_path / "smoke-venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True, timeout=300)
    venv_python = venv_dir / "bin" / "python"
    installed = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--python",
            str(venv_python),
            str(wheels[0]),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert installed.returncode == 0, installed.stderr
    assert (venv_dir / "bin" / "untaped").is_file()

    link_dir = tmp_path / "deps"
    link_dir.mkdir()
    purelib = Path(sysconfig.get_paths()["purelib"])
    for entry in purelib.iterdir():
        if (
            entry.name.startswith("untaped")
            or entry.name.startswith("__editable__")
            or entry.name.endswith(".pth")
            or entry.name == "__pycache__"
        ):
            continue
        os.symlink(entry, link_dir / entry.name, target_is_directory=entry.is_dir())
    env = dict(
        os.environ,
        PYTHONPATH=str(link_dir),
        UNTAPED_HOME=str(tmp_path / "smoke-home"),
    )
    version = subprocess.run(
        [str(venv_dir / "bin" / "untaped"), "--version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert version.returncode == 0, version.stderr
    assert version.stdout == f"{expected_version}\n"

    helped = subprocess.run(
        [str(venv_dir / "bin" / "untaped"), "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert helped.returncode == 0, helped.stderr
    assert "untaped" in helped.stdout


#: Private cyclopts internals ``_LazyPluginCommand`` and ``apply_marks`` rely on. Drift here
#: (a cyclopts upgrade within ``>=4.16,<5``) must fail loudly, not render oddly.
_CYCLOPTS_PRIVATE_INTERNALS = (
    "cyclopts.core._apply_parent_defaults_to_app",
    "cyclopts.core.App._commands",
    "cyclopts.core.App._name_transform",
    "cyclopts.command_spec.CommandSpec._resolved",
    "cyclopts.command_spec.CommandSpec.is_resolved",
    "cyclopts.command_spec.CommandSpec.group",
    "cyclopts.core.App._get_item",
    "cyclopts.core.App._meta_parent",
    "cyclopts.core.App.group",
)


def test_cyclopts_private_internals_used_by_lazy_mounts_exist() -> None:
    import cyclopts.command_spec
    import cyclopts.core

    app = App(name="probe")
    spec = cyclopts.command_spec.CommandSpec(import_path="probe:app", name="probe")
    missing = [
        path
        for path, present in zip(
            _CYCLOPTS_PRIVATE_INTERNALS,
            (
                callable(getattr(cyclopts.core, "_apply_parent_defaults_to_app", None)),
                isinstance(getattr(app, "_commands", None), dict),
                hasattr(app, "_name_transform"),
                hasattr(spec, "_resolved"),
                hasattr(spec, "is_resolved"),
                hasattr(spec, "group"),
                callable(getattr(app, "_get_item", None)),
                hasattr(app, "_meta_parent"),
                isinstance(app.group, tuple),
            ),
            strict=True,
        )
        if not present
    ]
    assert not missing, (
        "cyclopts internal API drift: bootstrap._LazyPluginCommand relies on "
        f"{', '.join(missing)}; update it (or pin cyclopts) before upgrading"
    )


@pytest.mark.parametrize(
    ("candidates", "expect_hint", "expect_quarantine"),
    [
        pytest.param([], True, False, id="bare"),
        pytest.param([plugin_candidate(_plugin("demo"))], False, False, id="plugin"),
        pytest.param(
            [make_candidate(_plugin("demo"), error=RuntimeError("x"))],
            False,
            True,
            id="quarantined",
        ),
    ],
)
def test_root_help_install_hint(
    candidates: list[PluginCandidate], expect_hint: bool, expect_quarantine: bool
) -> None:
    root = bootstrap.build_root_app(candidates=candidates)
    assert bool(bootstrap.composition().quarantine) is expect_quarantine
    result = CliInvoker().invoke(root.meta, ["--help"])
    assert result.exit_code == 0
    help_text = " ".join(result.stdout.split())
    assert (bootstrap.INSTALL_HINT in help_text) is expect_hint


@pytest.mark.usefixtures("_isolated_config")
@pytest.mark.parametrize(
    "argv", [["config", "list"], ["profile", "list"], ["doctor"], ["skills", "list"]]
)
def test_bare_management_commands_work(argv: list[str]) -> None:
    root = bootstrap.build_root_app(candidates=[])
    assert CliInvoker().invoke(root.meta, argv).exit_code == 0


class _ToolsProfile(BaseModel):
    greeting: str = "hi"
    token: str | None = None


def test_a_hyphenated_plugin_reads_its_overrides_with_underscores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from untaped.runtime.settings import get_config_section
    from untaped.runtime.settings_env import env_var_name

    tools = make_plugin("acme-tools", settings=_ToolsProfile)
    bootstrap.compose_root(candidates=[plugin_candidate(tools)])
    monkeypatch.setenv("UNTAPED_ACME_TOOLS__GREETING", "from env")
    monkeypatch.setenv("UNTAPED_ACME_TOOLS__TOKEN", "env-token")
    get_settings.cache_clear()

    settings = get_config_section("acme-tools", _ToolsProfile)

    assert (settings.greeting, settings.token) == ("from env", "env-token")
    assert env_var_name(["acme-tools", "greeting"]) == "UNTAPED_ACME_TOOLS__GREETING"


def test_a_hyphenated_plugin_reads_its_json_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from untaped.runtime.settings import get_config_section

    tools = make_plugin("acme-tools", settings=_ToolsProfile)
    bootstrap.compose_root(candidates=[plugin_candidate(tools)])
    monkeypatch.setenv("UNTAPED_ACME_TOOLS", '{"greeting": "blob"}')
    get_settings.cache_clear()

    assert get_config_section("acme-tools", _ToolsProfile).greeting == "blob"


def test_the_root_mounts_exactly_the_commands_on_core_s_class_in_its_order() -> None:
    from untaped.core.plugin import Core
    from untaped.sdk._names import kebab

    root = bootstrap.build_root_app(candidates=[])

    mounted = [name for name in root if not name.startswith("-")]
    on_class = [kebab(node.__name__.removesuffix("Group")) for node in Core.commands]
    assert mounted == on_class  # core's agents page lists commands in this order


def test_no_plugin_can_claim_a_root_command() -> None:
    root = bootstrap.build_root_app(candidates=[])
    management = [name for name in root if not name.startswith("-")]
    assert {"auth", "plugin"} <= set(management)
    for name in management:
        bootstrap.build_root_app(candidates=[make_candidate(_plugin(name))])
        assert [r.reason for r in bootstrap.composition().quarantine] == ["duplicate-name"], name


def test_the_console_entry_point_installs_signal_handling_before_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(bootstrap, "install_signal_handlers", lambda: calls.append("install"))
    monkeypatch.setattr(bootstrap, "run_root", lambda argv: calls.append(argv))

    bootstrap.main(["--version"])

    assert calls == ["install", ["--version"]]


def test_an_interrupt_while_plugins_load_exits_130_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted(argv: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(bootstrap, "install_signal_handlers", lambda: None)
    monkeypatch.setattr(bootstrap, "run_root", interrupted)

    with pytest.raises(SystemExit) as exited:
        bootstrap.main([])

    assert exited.value.code == 130
    assert exited.value.__suppress_context__


# --- help panels --------------------------------------------------------------


def _panel_rows(root: App) -> dict[str, list[str]]:
    """``{panel title: first word of each row}`` of the root's ``--help``."""
    result = CliInvoker().invoke(root.meta, ["--help"])
    assert result.exit_code == 0, result.output
    panels: dict[str, list[str]] = {}
    title = ""
    for line in result.stdout.splitlines():
        if line.startswith("╭"):
            title = line.strip("╭─ ").split(" ─")[0]
            panels[title] = []
        elif line.startswith("│ ") and line[2:3] != " ":
            panels[title].append(line[2:].split()[0])
    return panels


@pytest.mark.parametrize(
    ("candidates", "panels"),
    [
        # `project` is experimental, so core's own commands fill that panel too.
        pytest.param([], ["Commands", "Experimental", "Global options"], id="bare"),
        pytest.param(
            [plugin_candidate(_plugin("demo"))],
            ["Commands", "Plugins", "Experimental", "Global options"],
            id="plugin",
        ),
        pytest.param(
            [make_candidate(_plugin("demo"), error=RuntimeError("x"))],
            ["Commands", "Experimental", "Global options"],
            id="quarantined",
        ),
    ],
)
def test_root_help_panels(candidates: list[PluginCandidate], panels: list[str]) -> None:
    root = bootstrap.build_root_app(candidates=candidates)

    assert list(_panel_rows(root)) == panels


def test_a_home_that_does_not_resolve_is_reported_and_root_flags_still_print(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = bootstrap.build_root_app(candidates=[])
    monkeypatch.setenv("UNTAPED_HOME", "relative/home")
    assert CliInvoker().invoke(root.meta, ["--version"]).exit_code == 0
    result = CliInvoker().invoke(root.meta, ["plugin", "list"])
    assert result.exit_code == 4, result.output
    assert "error: UNTAPED_HOME" in result.stderr


@pytest.mark.usefixtures("home_run")
def test_core_s_removals_name_untaped_s_own_major_and_a_plugin_s_its_distribution() -> None:
    """The root binds no owner: a removal of one of core's keys reads ``12.0``."""
    from untaped.sdk.marks import owner, removal_text

    bootstrap.compose_root(candidates=[make_candidate(_plugin("acme"), "untaped-acme")])
    assert removal_text(12, owner("untaped")) == "12.0"
    assert removal_text(12, owner("acme")) == "untaped-acme 12.0"


@pytest.mark.usefixtures("home_run")
def test_core_s_behaviours_are_the_sdk_s_to_list_never_a_listing_of_its_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root lists no behaviour, and its class is never asked which it lists."""
    import untaped.sdk._behaviours as behaviours
    from untaped.runtime.composed import ComposedPlugin

    def loaded(*_: object) -> None:
        raise AssertionError("a plugin declaring no behaviour had its blocks loaded")

    monkeypatch.setattr(ComposedPlugin, "_held", property(loaded))
    result = bootstrap.compose_root(candidates=[make_candidate(_plugin("acme"))])
    assert "untaped" not in behaviours._LISTINGS
    assert "acme" in behaviours._LISTINGS
    core = next(plugin for plugin in result.plugins if plugin.root)
    assert core.deprecations == ()  # none declared: its blocks are never loaded


# --- a plugin whose commands can't be built -----------------------------------


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each plugin whose commands were built, in order; building ``bad``'s raises."""
    calls: list[str] = []
    build = mount.build_app

    def building(composed: mount.Mount, name: str) -> App:
        calls.append(name)
        if name == "bad":
            raise RuntimeError("cli import failed")
        return build(composed, name)

    monkeypatch.setattr(mount, "build_app", building)
    return calls


def test_a_plugin_whose_commands_cant_be_built_fails_only_them(built: list[str]) -> None:
    root = bootstrap.build_root_app(
        candidates=[make_candidate(_plugin("bad"), "bad-dist"), make_candidate(_plugin("good"))]
    )
    assert built == []  # nothing built at startup
    assert bootstrap.composition().quarantine == ()

    for argv in (["bad", "who"], ["bad", "--help"], ["bad"]):
        bad = CliInvoker().invoke(root.meta, argv)
        assert bad.exit_code == 4, argv
        assert (
            "plugin 'bad' from 'bad-dist' could not build its commands: "
            "RuntimeError: cli import failed"
        ) in bad.stderr
    good = CliInvoker().invoke(root.meta, ["good", "who"])
    assert good.exit_code == 0, good.stderr
    assert built == ["bad", "good"]  # bad's build ran once
    assert _panel_rows(root)["Plugins"] == ["bad", "good"]


def test_completion_survives_a_plugin_whose_commands_cant_be_built(
    built: list[str], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    root = bootstrap.build_root_app(
        candidates=[make_candidate(_plugin("bad")), make_candidate(_plugin("goodcap"))]
    )
    capsys.readouterr()

    # Through ``--install-completion``'s own path, which calls generate_completion.
    installed = root.install_completion(
        shell="bash", output=tmp_path / "untaped.bash", add_to_startup=False
    )

    assert "goodcap" in installed.read_text()
    assert capsys.readouterr().err == ""


def test_completion_offers_paths_after_dash_c() -> None:
    script = bootstrap.build_root_app(candidates=[]).generate_completion(shell="bash")

    lines = script.splitlines()
    after = [lines[index + 1].strip() for index, line in enumerate(lines) if line.strip() == "-C)"]
    assert after
    assert all("compgen -f" in line for line in after), after


@pytest.mark.usefixtures("built")
def test_run_root_reports_commands_that_cant_be_built_as_json_with_exit_4(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["bad", "--help", "--format=json"]
    with pytest.raises(SystemExit) as failed:
        bootstrap.run_root(argv, candidates=[make_candidate(_plugin("bad"), "bad-dist")])
    assert failed.value.code == 4
    error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert (error["level"], error["category"], error["system"], error["exit_code"]) == (
        "error",
        "config",
        "bad",
        4,
    )
    assert error["message"] == (
        "plugin 'bad' from 'bad-dist' could not build its commands: RuntimeError: cli import failed"
    )


def test_root_help_names_the_first_step(_isolated_config: Path) -> None:
    root = bootstrap.build_root_app(candidates=[])

    helped = " ".join(CliInvoker().invoke(root.meta, ["--help"]).stdout.split())

    assert "Start with untaped setup, one screen for a profile's settings and logins" in helped
    assert "untaped setup plan lists the same steps as commands" in helped
    assert CliInvoker().invoke(root.meta, ["setup", "plan", "--help"]).exit_code == 0
