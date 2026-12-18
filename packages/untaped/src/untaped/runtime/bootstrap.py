"""Plugin composition root for the ``untaped`` command line.

Every plugin is discovered through the ``untaped.plugins``
entry-point group and validated before settings registration or app
mounting. Only plugins that survive validation
contribute command trees, settings sections, skills, or doctor checks.
"""

from __future__ import annotations

import inspect
import sys
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from importlib import metadata
from itertools import chain
from typing import TYPE_CHECKING, Annotated, Any

from cyclopts import App, Group, Parameter
from cyclopts.command_spec import CommandSpec
from cyclopts.core import _apply_parent_defaults_to_app

from untaped.core.commands.plugins import INSTALL_HINT
from untaped.core.commands.skills import check_installed_skills, composed_skills
from untaped.core.settings import NAME
from untaped.core.skills import PackagedSkill
from untaped.runtime.cli_run import given_tokens, report_errors, run_cyclopts_app
from untaped.runtime.declaration import Declaration
from untaped.runtime.default_format import apply_default_format, note_requested_format
from untaped.runtime.help_panels import GLOBAL_OPTIONS_GROUP, PLUGINS_GROUP
from untaped.runtime.mount import Dispatched, Mount, add_commands, dispatching, repairs_at
from untaped.runtime.registry import (
    CompositionResult,
    PluginCandidate,
    QuarantineRecord,
    build_plugin_app,
    check_plugin_name,
    compose,
    discover_candidates,
    kept_declaration,
    section_settings,
)
from untaped.runtime.root_options import (
    RootLine,
    _root_callback_signature,
    _root_options,
    _RootOption,
    applied_root_options,
    dispatch_line,
    resolve_command,
    working_directory_kept,
)
from untaped.runtime.run_output import derived_exit_code, exit_on_counted_failure
from untaped.runtime.settings import (
    register_profile_settings,
    reset_config_registry,
)
from untaped.runtime.stability_help import apply_marks, docs_footer, mark_app, panel_for
from untaped.sdk._behaviours import bind_behaviours
from untaped.sdk._process_groups import install as install_signal_handlers
from untaped.sdk._replacement import children
from untaped.sdk._run import Run, current_run, run_or_none, run_scope
from untaped.sdk._schema import place_home_only
from untaped.sdk.errors import ConfigError, ExitCode
from untaped.sdk.marks import bind_owners
from untaped.sdk.network.credentials import bind_credentials
from untaped.sdk.storage._refs import refresh
from untaped.sdk.storage._serve_scope import current_call

if TYPE_CHECKING:
    from untaped.runtime.composed import ComposedPlugin
    from untaped.sdk._behaviours import DeprecatedBehaviour
    from untaped.sdk.network.credentials import Credential


def _shell_app() -> App:
    return App(
        name=NAME,
        help=(
            "One command line for DevOps workflows: the plugins installed with it "
            "share one config file, profiles and output rules.\n\n"
            "Start with `untaped setup`, one screen for a profile's settings and logins; "
            "`untaped setup plan` lists the same steps as commands."
        ),
    )


_COMPOSED_RESULT: CompositionResult | None = None
#: The root :func:`build_root_app` last built, which :func:`root_app` reads.
_BUILT_ROOT: App | None = None

#: The run :func:`run_root` started and the line its token pass left, until the
#: root callback takes them over (dispatcher state: an invocation nested in a
#: command starts its own).
_STARTED: ContextVar[tuple[Run, RootLine] | None] = ContextVar("untaped_started_run", default=None)


def _register_sections(result: CompositionResult) -> None:
    """Register every composed plugin's settings sections, core's included, and only theirs.

    Runs after validation succeeds, so a plugin that fails any check
    registers nothing, and again whenever the registry is rebuilt for the
    remembered composition (:func:`_reregister`). The sections an earlier
    composition registered are dropped first, so a plugin of the same name
    with other settings never meets them. Each plugin's distribution
    is bound as the owner its deprecations name (the root's none: its
    removals name untaped's own major), and its listed behaviours as its own
    (read only when one of them first warns). The root's behaviours are the
    SDK's to list (:func:`untaped.sdk._behaviours.behaviour_owner` reads one nobody
    lists as core's), so asking who lists one never imports core's class. The
    setting each ``Dir(at=...)`` names is marked home-only in its section.
    """
    reset_config_registry()
    bind_owners(
        {
            plugin.name: plugin.plugin_ref.distribution
            for plugin in result.plugins
            if not plugin.root
        }
    )
    # read when first asked, so a start imports no plugin class
    bind_behaviours(
        {plugin.name: _deprecations(plugin) for plugin in result.plugins if not plugin.root}
    )
    bind_credentials(
        {plugin.name: _credentials(plugin) for plugin in result.plugins if plugin.credential_names}
    )
    for plugin in result.plugins:
        # a Dir's at= setting is home-only, read from the declaration: no class is imported
        placed = (tuple(block.at.split(".")) for block in plugin.decl.blocks if block.at)
        place_home_only(plugin.settings, placed)
        register_profile_settings(plugin.name, section_settings(plugin), plugin.stability)


def _deprecations(plugin: ComposedPlugin) -> Callable[[], Sequence[DeprecatedBehaviour]]:
    """A function reading ``plugin``'s deprecated behaviours when called."""
    return lambda: plugin.deprecations


def _credentials(plugin: ComposedPlugin) -> Callable[[], Sequence[Credential[Any]]]:
    """A function reading ``plugin``'s credentials when called."""
    return lambda: plugin.credentials


#: Each root composition attached to a run, by the id of the run's composition (:func:`attached`).
_ATTACHED: dict[int, CompositionResult] = {}


def attached() -> CompositionResult | None:
    """The root composition attached to the current run; ``None`` outside one.

    A run of another composition (the testing kit's, a nested check's) has
    none, so nothing judges its plugins by the root's. What a run's records
    about its plugins (:mod:`untaped.core.run_uses`) and the error
    boundary's translations (:mod:`untaped.runtime.missing_names`) read.
    """
    run = run_or_none()
    return None if run is None else _ATTACHED.get(id(run.composition))


def _attach(run: Run, result: CompositionResult) -> None:
    """Attach the root composition ``result`` to the invocation's ``run``, and warn.

    Only the root composition warns about its quarantined plugins, one
    warning each, through the run's sink: a composition nested in a command
    (a plugin check, the surface walk, the testing kit's) is never attached
    to a run, so it never warns again.
    """
    from untaped.runtime.run import composition_of  # noqa: PLC0415 - a start runs no command

    mount = result.mount
    composition = composition_of(mount.declaration, mount.settings, mount.plugins)
    _ATTACHED[id(composition)] = result
    weakref.finalize(composition, _ATTACHED.pop, id(composition), None)
    run.attach(composition)
    for record in result.quarantine:
        run.diag.warning(
            f"plugin {record.name!r} from {record.distribution!r} quarantined "
            f"[{record.reason}]: {record.detail}"
        )
    from untaped.runtime.run_output import show_held  # noqa: PLC0415 - beside the attach

    show_held()  # deprecations its plugins' modules raised while it was composed


def compose_root(
    *,
    candidates: Sequence[PluginCandidate] | None = None,
) -> CompositionResult:
    """Discover, validate, and register one composition.

    Discovery (entry-point candidates, or ``candidates`` when given) runs BEFORE any
    settings registration or resolution; registration happens only after every
    surviving plugin validates. Remembers the composition for :func:`reset`.
    Warns about nothing: the root warns about its quarantined plugins once it
    attaches the composition to the invocation's run.

    Raises ``RuntimeError`` inside a contract call: the composition is
    process-global, so a provider composing would swap it under the providers
    ``gather`` runs beside it (``docs/contracts.md``).
    """
    global _COMPOSED_RESULT
    _refuse_inside_a_contract_call()
    candidates = discover_candidates() if candidates is None else candidates
    result = compose(candidates)
    _register_sections(result)
    _COMPOSED_RESULT = result
    return result


def _refuse_inside_a_contract_call() -> None:
    call = current_call()
    if call is not None:
        raise RuntimeError(
            f"{call.caller} composed the root inside a contract call; a contract method "
            "must not change process-global state such as the composition"
        )


@contextmanager
def kept_composition() -> Iterator[None]:
    """Bring back the composition (and its settings registrations) the block started with.

    The profile override is left as it is (a plugin's check runs under the
    user's ``--profile``), as are the run's root flags. Raises
    ``RuntimeError`` inside a contract call, as :func:`compose_root` does,
    since leaving the block re-registers the settings.
    """
    global _COMPOSED_RESULT, _BUILT_ROOT
    _refuse_inside_a_contract_call()
    previous, previous_root = _COMPOSED_RESULT, _BUILT_ROOT
    try:
        yield
    finally:
        _COMPOSED_RESULT, _BUILT_ROOT = previous, previous_root
        _reregister()


@contextmanager
def composed_with(candidates: Sequence[PluginCandidate]) -> Iterator[CompositionResult]:
    """Compose ``candidates`` for the block, then bring back the composition before it.

    The block runs under that composition: a child of the current run with
    its own section reads, else a run of its own, so the kinds and settings
    it reads are those plugins'.
    """
    from untaped.runtime.run import (  # noqa: PLC0415 - the run imports the root
        _section_reader,
        build_run,
        composition_of,
        entered,
    )

    with kept_composition():
        result = compose_root(candidates=candidates)
        declaration, settings = result.mount.declaration, result.mount.settings
        run = run_or_none()
        if run is None:
            with entered(build_run(declaration, settings, result.mount.plugins)):
                yield result
            return
        child = replace(
            run,
            composition=composition_of(declaration, settings, result.mount.plugins),
            picks=_section_reader(),
        )
        with run_scope(child):
            yield result


def _reregister() -> None:
    if _COMPOSED_RESULT is not None:
        _register_sections(_COMPOSED_RESULT)
    else:
        reset_config_registry()
        bind_owners({})
        bind_behaviours({})
        bind_credentials({})


def composition() -> CompositionResult:
    """The composition the last :func:`compose_root` (or :func:`build_root_app`) remembered."""
    if _COMPOSED_RESULT is None:
        raise RuntimeError("nothing composed yet; call compose_root() or build_root_app() first")
    return _COMPOSED_RESULT


def reset() -> None:
    """Clear invocation-scoped state back to the just-composed composition.

    Clears the settings caches and the config registry, then re-registers
    the just-composed core and plugins. Exists for test isolation; never
    called implicitly between user invocations.
    """
    _reregister()


def _clear_for_tests() -> None:
    """Drop the remembered composition and root entirely (test isolation only)."""
    global _COMPOSED_RESULT, _BUILT_ROOT
    _COMPOSED_RESULT = None
    _BUILT_ROOT = None
    reset()


def _resolve_version() -> str:
    try:
        return metadata.version(NAME)
    except metadata.PackageNotFoundError as exc:
        raise ConfigError(
            f"shell {NAME!r} could not resolve version from distribution {NAME!r}"
        ) from exc


def build_root_app(
    *,
    candidates: Sequence[PluginCandidate] | None = None,
) -> App:
    """Compose core plus plugins and return the root app.

    Mounts core's commands (those on ``Core``'s class) at the root from the
    declaration and each validated plugin's sub-app under its plugin name,
    wires ``--version`` to installed-distribution metadata, installs
    position-independent root options, and registers shell completion. In
    tests, drive ``app.meta`` through :class:`~untaped.sdk.testing.CliInvoker` (or
    :func:`~untaped.runtime.cli_run.run_cyclopts_app`), never by calling it directly:
    the root reads the tokens as given only there. Run via :func:`run_root`
    in production.
    """
    candidates = list(candidates) if candidates is not None else list(discover_candidates())
    result = compose_root(candidates=candidates)
    root = _shell_app()
    root.meta.group_parameters = GLOBAL_OPTIONS_GROUP
    if all(plugin.root for plugin in result.plugins) and not result.quarantine:
        root.help = f"{root.help}\n\n{INSTALL_HINT}"
    for plugin in result.plugins:
        if plugin.root:
            _mount_root(root, result.mount, plugin.name)
        else:
            _mount_plugin(root, plugin)
    _mount_disabled(root, result)
    docs_footer(root, "untaped docs")
    root.version = _resolve_version
    _carry_version(root)
    root.config = (apply_default_format,)
    skills = composed_skills(result)
    _install_root_callback(
        root,
        _root_options(),
        result=result,
        after_command=lambda tokens, ran, failed: _check_skills_after(
            root, tokens, ran, skills, failed=failed
        ),
    )
    for flag in chain(root.help_flags, root.version_flags):
        root[flag].group = (GLOBAL_OPTIONS_GROUP,)
    root.register_install_completion_command(group=GLOBAL_OPTIONS_GROUP, help=_COMPLETION_HELP)
    global _BUILT_ROOT
    _BUILT_ROOT = root
    return root


def root_app() -> App:
    """The root :func:`build_root_app` last built, which ``untaped docs`` describes."""
    if _BUILT_ROOT is None:
        raise RuntimeError("no root app built yet; call build_root_app() first")
    return _BUILT_ROOT


def root_command(token: str) -> str | None:
    """The root command ``token`` selects in the root :func:`build_root_app` last built.

    As dispatch would pick it (exact names, then deprecated aliases, then the
    one loose match); ``None`` when no command, core's or a plugin's, has it.
    """
    return resolve_command(root_app(), token)


def _mount_root(root: App, mount: Mount, name: str) -> None:
    """Mount the root plugin ``name``'s commands (core's) at the root, from the declaration."""
    plugin = mount.declaration.plugin(name)
    add_commands(root, mount, name)
    for node in plugin.commands:
        apply_marks(root[node.name], path=(node.name,))


class _LazyPluginCommand(CommandSpec):
    """Cyclopts lazy command for a plugin's commands, built from its declaration.

    Cyclopts lists an unresolved :class:`CommandSpec` from its ``help``
    without resolving it, and resolves it only when dispatch selects the
    command. Resolution builds the plugin's app exactly once and applies the same
    parent defaults an eager ``App.command(sub)`` mount would, against the
    root the command was mounted on (not whichever app dispatch passes in,
    which may be the meta app). The private cyclopts internals touched here
    are pinned by ``uv.lock`` and guarded by the internals tests in
    ``packages/untaped/tests/untaped/runtime/test_bootstrap.py``.
    """

    def __init__(self, plugin: ComposedPlugin, mount_parent: App) -> None:
        super().__init__(
            import_path=f"<plugin {plugin.name}>",
            name=plugin.name,
            help=plugin.decl.summary,
            group=_root_panel(plugin),  # placed without importing the plugin
        )
        self._plugin = plugin
        self._mount_parent = mount_parent

    def resolve(self, parent_app: App) -> App:
        """Build and cache the plugin app (or its failing stand-in) on first access."""
        resolved = self._resolved
        if resolved is not None:
            return resolved
        built = build_plugin_app(self._plugin)
        app = _unbuildable_app(built) if isinstance(built, QuarantineRecord) else built
        _apply_parent_defaults_to_app(app, self._mount_parent)
        _carry_version(app)
        for flag in chain(app.help_flags, app.version_flags):
            app[flag].show = False
        if app._name_transform is None:
            app.name_transform = self._mount_parent.name_transform
        # Once resolved, cyclopts lists the app by its own group, not the command's.
        _place(app, self._plugin)
        apply_marks(app, path=(self._plugin.name,))
        _docs_footers(app, self._plugin.name)
        self._resolved = app
        return app


def _carry_version(app: App) -> None:
    """Give every command under ``app`` that names no version of its own ``app``'s.

    Cyclopts copies a parent's version only onto a sub-app mounted after it
    is set, and a command without one prints the version of the package that
    built it (cyclopts' own, for a mounted declaration). Unresolved lazy
    commands are skipped; each carries the version on when it resolves.
    """
    seen: set[int] = set()
    todo = [app]
    while todo:
        each = todo.pop()
        if id(each) in seen:
            continue
        seen.add(id(each))
        for _, sub in children(each, resolve=False):
            if sub.version is None:
                sub.version = each.version
            todo.append(sub)


def _docs_footers(app: App, name: str) -> None:
    """Give every help screen of plugin ``name``'s app a docs footer it lacks.

    A command keeps the address of its own page it was built with; the
    plugin's app and a group without one get the plugin's page,
    ``untaped docs NAME``. A command without an epilogue of its own shows its
    parent's, so it keeps the stability line it inherits and gets the footer
    through it.
    """
    seen: set[int] = set()
    todo = [app]
    while todo:
        each = todo.pop()
        if id(each) in seen:
            continue
        seen.add(id(each))
        if each is app or each.help_epilogue is not None:
            docs_footer(each, f"untaped docs {name}", keep=True)
        todo.extend(sub for _, sub in children(each, resolve=True))


def _unbuildable_app(failure: QuarantineRecord) -> App:
    """Stand-in for a plugin whose commands failed to build.

    Every invocation, ``--help`` included (it declares no help or version
    flags), fails with a ``ConfigError`` (exit 4) attributed to the
    plugin; nothing is unregistered and other plugins are unaffected.
    """
    message = (
        f"plugin {failure.name!r} from {failure.distribution!r} "
        f"could not build its commands: {failure.detail}"
    )
    return _failing_app(failure.name, "Unavailable: its commands could not be built.", message)


def _disabled_app(record: QuarantineRecord) -> App:
    """Stand-in for a plugin composition quarantined, hidden from help.

    Running one of its commands says why it is disabled and what to do,
    exit 4 (the install needs fixing), instead of "unknown command".
    """
    message = (
        f"{record.name} is disabled [{record.reason}]; {record.fix}"
        if record.fix
        else f"{record.name} is disabled [{record.reason}]: {record.detail}"
    )
    stub = _failing_app(record.name, "Disabled: see `untaped plugin list`.", message)
    stub.show = False
    return stub


#: What ``--install-completion`` writes, said before it runs (cyclopts writes it).
_COMPLETION_HELP = """Install shell completion for the commands installed now.

It writes a completion script for the shell --shell names (else the one
$SHELL names) to that shell's completion folder, or to --output: bash's
~/.local/share/bash-completion/completions/untaped, zsh's
~/.zsh/completions/_cyclopts_untaped (oh-my-zsh's custom completions folder
when it has one), fish's ~/.config/fish/completions/untaped.fish. For bash it
also adds a line that loads the script to ~/.bashrc, and for zsh outside
oh-my-zsh one that adds its folder to fpath at the top of ~/.zshrc, unless
the file has it already.

The script lists the commands installed when it runs: run it again after an
upgrade, or after installing or removing a plugin."""


def _commandless_app(plugin: ComposedPlugin) -> App:
    """A plugin's page when it mounts no commands: what it is, and where its pages are."""
    name = plugin.name
    stub = App(
        name=name,
        help=f"{plugin.decl.summary}\n\n{name} has no commands: its pages say what it adds.",
        version_flags=(),
        show=False,
    )
    docs_footer(stub, f"untaped docs {name}")
    return stub


def _failing_app(name: str, about: str, message: str) -> App:
    """An app whose every invocation, ``--help`` included, raises ``ConfigError(message)``."""
    stub = App(name=name, help=about, help_flags=(), version_flags=())

    @stub.default
    def _fail(*tokens: Annotated[str, Parameter(allow_leading_hyphen=True)]) -> None:
        note_requested_format(tokens)
        raise ConfigError(message, system=name)

    setattr(_fail, _UNBUILDABLE_ATTR, True)
    return stub


_UNBUILDABLE_ATTR = "__untaped_unbuildable__"


def fail_if_unbuildable(app: App) -> None:
    """Raise the stand-in's ``ConfigError`` when ``app`` is a plugin that could not be built."""
    command = app.default_command
    if command is not None and getattr(command, _UNBUILDABLE_ATTR, False):
        command()


def _root_panel(plugin: ComposedPlugin) -> Group:
    """The root help panel of ``plugin``'s command: Plugins, or its stability panel."""
    return PLUGINS_GROUP if plugin.stability is None else panel_for(plugin.stability)


def _place(app: App, plugin: ComposedPlugin) -> None:
    """Put a plugin's app in its root panel, however it was mounted (its own group is ignored)."""
    app.group = (_root_panel(plugin),)
    if plugin.stability is not None:
        mark_app(app, plugin.stability, source="plugin")  # its mark: help line and side table


def _mount_plugin(root: App, plugin: ComposedPlugin) -> None:
    """Mount one composed plugin's commands, built the first time one is dispatched.

    A plugin with no commands gets a hidden page under its name instead, so
    ``untaped NAME`` says so rather than showing the root's help.
    """
    if not plugin.has_commands:
        if plugin.name not in root:
            root.command(_commandless_app(plugin))
        return
    if plugin.name in root:
        del root[plugin.name]
    root._commands[plugin.name] = _LazyPluginCommand(plugin, root)


def _mount_disabled(root: App, result: CompositionResult) -> None:
    """Mount a stand-in under each quarantined plugin's name that nothing else holds.

    A plugin that composed holds its name even with no commands mounted.
    """
    composed = {plugin.name for plugin in result.plugins}
    for record in result.quarantine:
        if record.name in root or record.name in result.taken or record.name in composed:
            continue
        try:
            check_plugin_name(record.name)
        except ConfigError:
            continue
        root.command(_disabled_app(record))


def _check_skills_after(
    root: App,
    tokens: list[str],
    ran: Sequence[Dispatched],
    skills: Mapping[str, PackagedSkill],
    *,
    failed: bool,
) -> None:
    """Run the per-run installed-skills check after a command.

    Skipped for bare ``untaped``, root flags (``--help``, ``--version``) and
    a command marked ``repairs``, its help and a bad flag included. After a
    failed or previewing command (``--dry-run``, ``Confirm.as_dry_run()``,
    which the dispatched command says itself: :class:`Dispatched`) it writes
    nothing: ``warn`` still reports, ``auto`` waits for the next successful
    command. Never lets the check break the command.
    """
    if not tokens or tokens[0].startswith("-"):
        return
    try:
        if _repairs(root, tokens):
            return
        preview = bool(ran) and ran[0].preview
        check_installed_skills(skills, allow_updates=not (failed or preview))
    except Exception:
        return


def _repairs(root: App, tokens: list[str]) -> bool:
    """Whether ``tokens`` select a command marked ``repairs``, however it ended."""
    app = root
    for token in tokens:
        name = None if token.startswith("-") else resolve_command(app, token)
        if name is None:
            break
        app = app[name]
    return app is not root and repairs_at(app) is True


def _refresh_reference(command_tokens: Sequence[str]) -> None:
    """Keep this install's registered reference in step with the root composition.

    Every start compares, so a write that failed or met a busy lock is
    tried again by the next; one where nothing changed only reads the file.
    It runs here, under the composition the root mounted, never a narrower
    one a command composes. A command waits for a busy lock, since a prune
    elsewhere waits on the same one; root ``--help`` and ``--version`` never
    wait, and print even when the home doesn't resolve (the refresh never
    raises).
    """
    refresh(wait=bool(command_tokens) and not command_tokens[0].startswith("-"))


@contextmanager
def _started(
    tokens: Sequence[str], declaration: Declaration | None
) -> Iterator[tuple[Run, RootLine]]:
    """Start the invocation of ``tokens``: its one run, then its root options applied onto it.

    The token pass reads the line by ``declaration``'s token shapes (with
    none, :func:`run_root` reads it by the composition's, so only when the root
    options apply differs, never what the tokens mean), and the run's rendering
    is fixed from what it names (:func:`_fix_rendering`). The
    run is current for the block; the root attaches the composition to it
    once built (:func:`_attach`). Its home resolves on first read, so a home
    that doesn't resolve fails only what reads it, through the run's sink,
    and a command that never reads it (root ``--help``, ``--version``, a
    group's help) still runs.
    """
    from untaped.runtime.run import entered, start_run  # noqa: PLC0415 - a start runs no command

    with entered(start_run()) as run, working_directory_kept():  # a -C ends with the run
        note_requested_format(tokens)  # a bad root option reports in the format asked for
        line = applied_root_options(run, tokens, _root_options(), declaration)
        _fix_rendering(run, line)
        marker = _STARTED.set((run, line))
        try:
            yield run, line
        finally:
            _STARTED.reset(marker)


def _fix_rendering(run: Run, line: RootLine, root: App | None = None) -> None:
    """Fix ``run``'s rendering from what ``line`` names, when it can be told yet.

    Before anything else is emitted, and once: the dispatch and the
    command's parse then change neither its format nor its theme
    (:meth:`untaped.sdk._run.Run.render_with` fixes the run's policy too). A first word no
    declaration holds needs the composed ``root`` to tell it is an unknown
    command (:meth:`RootLine.rendering`).
    """
    rendering = line.rendering(root)
    if rendering is not None:
        run.render_with(rendering)


@contextmanager
def _invocation(tokens: Sequence[str], result: CompositionResult, root: App) -> Iterator[RootLine]:
    """The line under the run :func:`run_root` started, or a run started here for ``tokens``.

    The root app driven directly (a test's ``app.meta``) starts its own run
    over the composition it mounted (``root``), reading the line by its
    declaration.
    """
    started = _STARTED.get()
    if started is not None and current_run() is started[0]:
        marker = _STARTED.set(None)  # an invocation nested in the command starts its own
        try:
            yield started[1]
        finally:
            _STARTED.reset(marker)
        return
    with _started(tokens, result.mount.declaration) as (run, line):
        if not line.placed:
            _fix_rendering(run, line, root)
        _attach(run, result)
        yield line


def _record_uses(ran: Sequence[Dispatched]) -> None:
    """Record what the command was seen using, once the recorder is loaded (core's own
    commands load it; a plugin's only when a warning did)."""
    recorder = sys.modules.get("untaped.core.run_uses")
    result = attached()
    if recorder is not None and ran and result is not None:
        words = result.mount.declaration.words(ran[-1].decl)
        recorder.flush(" ".join(("untaped", *words)))


def _install_root_callback(
    app: App,
    root_options: dict[str, _RootOption],
    *,
    result: CompositionResult,
    after_command: Callable[[list[str], Sequence[Dispatched], bool], None] | None = None,
) -> None:
    # The meta app must not intercept --help/--version: that would render the
    # meta callback instead of the inner app's command listing. The inner app
    # handles both flags after the root options are consumed.
    app.meta.help_flags = ()
    app.meta.version_flags = ()
    # Keep ``--`` in the forwarded tokens: the meta parse must not consume it,
    # so the command sees it and root options never match past it.
    app.meta.end_of_options_delimiter = ""

    def _dispatch_root(ran: Sequence[Dispatched], line: RootLine) -> object:
        dispatched = False
        command_tokens = line.tokens
        failed = True
        try:
            with report_errors():
                dispatched = True
                # What dispatch reports before the command parses (the reference
                # refresh's warning, deprecated command and option notices)
                # follows the --format the tokens ask for.
                note_requested_format(command_tokens)
                _refresh_reference(command_tokens)
                outcome = dispatch_line(app, line)
                # A command that emitted a failure and returned still fails.
                exit_on_counted_failure()
                failed = False
                return outcome
        except SystemExit as exc:
            exc.code = derived_exit_code(exc.code)
            failed = exc.code not in (0, None)
            raise
        finally:
            if dispatched:
                _record_uses(ran)
            # Runs on failures too: a stale skill is a likely cause of one.
            if after_command is not None and dispatched:
                after_command(command_tokens, ran, failed)

    def _root_callback(*tokens: str, **_unused: object) -> object:
        # One run covers the invocation, its output the command and the checks
        # after it, so their warnings follow the command's --format: root --help
        # and --version, and any command it dispatches. The pass reads the line
        # as given: the meta parse split its short clusters (`-n5` into `-n -5`).
        with (
            given_tokens(app.meta) as given,
            dispatching() as ran,
            _invocation(tokens if given is None else given, result, app) as line,
        ):
            return _dispatch_root(ran, line)

    signature = _root_callback_signature(root_options)
    _root_callback.__signature__ = signature  # type: ignore[attr-defined]
    _root_callback.__annotations__ = {
        parameter.name: parameter.annotation
        for parameter in signature.parameters.values()
        if parameter.annotation is not inspect.Parameter.empty
    }
    app.meta.default(_root_callback)


def run_root(
    tokens: Iterable[str] | None = None,
    *,
    candidates: Sequence[PluginCandidate] | None = None,
    console: Any | None = None,
    error_console: Any | None = None,
) -> object:
    """Start the invocation's run, compose the root app into it and run it: the ``main()``.

    Before anything else, one pass over the tokens applies the root options,
    reading the line by the kept declaration's token shapes, and starts the
    run, its rendering fixed from what the line names; then the root is
    composed (with no declaration kept, the line is read by its declaration
    now, and a first word no declaration holds is told an unknown command by
    the root app, the rendering fixed then, before anything is emitted) and
    its composition attached to the run, then the tokens are dispatched
    under it. The run's output spans all of it, so composition
    warnings (a quarantined plugin) follow the ``--format`` the tokens ask
    for, like an error found before parsing.
    """
    argv = list(tokens) if tokens is not None else sys.argv[1:]
    found = list(discover_candidates()) if candidates is None else list(candidates)
    with _started(argv, kept_declaration(found)) as (run, line):
        root = build_root_app(candidates=found)
        result = composition()
        if not line.placed:  # no declaration kept, or a word it doesn't hold
            line.read(line.tokens, _root_options(), result.mount.declaration)
            _fix_rendering(run, line, root)
        _attach(run, result)
        return run_cyclopts_app(root.meta, argv, console=console, error_console=error_console)


def main(argv: Sequence[str] | None = None) -> None:
    """Console-script entry point for the ``untaped`` command line.

    It installs untaped's SIGINT, SIGTERM and SIGHUP handling first, which
    passes them on to every child process (:mod:`untaped.sdk.process`). An
    interrupt before the run handles them (while plugins load) exits 130
    without a traceback; after SIGTERM or SIGHUP, untaped still ends by it.
    """
    install_signal_handlers()
    try:
        run_root(argv)
    except KeyboardInterrupt:
        raise SystemExit(ExitCode.INTERRUPTED) from None


__all__ = [
    "build_root_app",
    "compose_root",
    "fail_if_unbuildable",
    "main",
    "reset",
    "run_root",
]
