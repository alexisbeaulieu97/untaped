"""The mount: a composed plugin's commands, parsed from the declaration and run.

Composition (:mod:`untaped.runtime.composition`) reads the plugin classes into
a :class:`~untaped.runtime.declaration.Declaration`; the mount makes that
declaration a command line. Each command's options become the parameters of
one generated Cyclopts command, whose call turns the tokens given into the
command's data, validates it as the command class, has each field core owns
fill itself from its flags (:meth:`~untaped.sdk._block.FieldBlock._fill`), runs
``run`` under the invocation's run (one the mount builds only when no
invocation opened one: :func:`untaped.runtime.run.current_or_built`) and
prints what it returns.

The rest of core reads a composed plugin through its
:class:`~untaped.runtime.composed.ComposedPlugin`, an accessor over its
declaration that imports the plugin class only when asked.
"""

from __future__ import annotations

import inspect
import re
import sys
import types
import typing
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cached_property, partial
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeGuard, cast, get_args, get_origin

from cyclopts import App, Group, Parameter
from pydantic import BaseModel, ValidationError

from untaped.runtime.cli_run import report_errors
from untaped.runtime.declaration import (
    BlockDecl,
    CommandDecl,
    Declaration,
    GroupDecl,
    OptionDecl,
    Problem,
    Quarantined,
    StabilityDecl,
    UseDecl,
    target_of,
)
from untaped.runtime.default_format import follows_user_format
from untaped.runtime.registry import resolve_target
from untaped.runtime.stability_help import DEPRECATED_OPTIONS, docs_footer, mark_app
from untaped.runtime.stability_marks import deprecated_alias
from untaped.sdk._block import FieldBlock, Invocation
from untaped.sdk._confirm import Confirm, DryRun
from untaped.sdk._input_blocks import Stdin
from untaped.sdk._output import Output
from untaped.sdk._run import Run, note_printed
from untaped.sdk._stdin import read_stdin_text
from untaped.sdk._stream import _Stream
from untaped.sdk._value_types import File
from untaped.sdk.errors import Failed, Matched, UntapedError, UsageError, first_validation_error
from untaped.sdk.marks import Deprecated, Stability, deprecated, experimental
from untaped.sdk.plugin import Command, Plugin, field_block, held_by
from untaped.sdk.plugin import Group as CommandGroup

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic.fields import FieldInfo

    from untaped.runtime.composition import PluginEntry


def format_default(value: object) -> str:
    """Help text for a ``--format`` default; ``table`` defers to the overrides."""
    shown = getattr(value, "value", value)
    return "table, or UNTAPED_FORMAT / untaped.ui.format" if shown == "table" else str(shown)


@dataclass(frozen=True)
class Mount:
    """One composition of plugin classes: the declaration, and each class imported when needed.

    A start reads the declaration (from core's declaration cache, or composed
    just now) and imports no plugin class: dispatch imports the one whose
    command runs, ``doctor`` and ``setup`` the ones whose blocks they read.
    """

    declaration: Declaration
    #: The composed plugin classes, by plugin name, each imported on first read.
    plugins: Mapping[str, type[Plugin]]
    #: Each composed plugin's settings model, from its own (leaf) module.
    settings: Mapping[str, type[BaseModel]]
    #: Every problem composition found in each plugin it refused, by plugin name.
    problems: dict[str, tuple[Problem, ...]] = field(default_factory=dict, compare=False)
    _found: dict[str, Mapping[tuple[str, ...], type[Command[Any]]]] = field(
        default_factory=dict, compare=False, repr=False
    )

    @classmethod
    def of(
        cls, declaration: Declaration, classes: Mapping[str, type[Plugin]] | None = None
    ) -> Mount:
        """The mount of ``declaration``, with ``classes`` already imported (by plugin name)."""
        classes = classes or {}
        plugins = _Loaded(
            [plugin.name for plugin in declaration.plugins],
            partial(_plugin_class, declaration),
            dict(classes),
        )
        settings = _Loaded(
            [plugin.name for plugin in declaration.plugins],
            partial(_settings_model, declaration, plugins),
            {name: each.settings for name, each in classes.items()},
        )
        return cls(declaration=declaration, plugins=plugins, settings=settings)

    def kept(self, refused: tuple[Quarantined, ...], *, dropped: Iterable[str] = ()) -> Mount:
        """This mount recording ``refused``, without the ``dropped`` plugins it composed."""
        names = set(dropped)
        declaration = self.declaration.model_copy(
            update={
                "plugins": tuple(p for p in self.declaration.plugins if p.name not in names),
                "kinds": tuple(k for k in self.declaration.kinds if k.plugin not in names),
                "quarantined": refused,
            }
        )
        return replace(self, declaration=declaration)

    def with_uses(
        self, uses: Mapping[str, tuple[UseDecl, ...]], lockstep: frozenset[str] = frozenset()
    ) -> Mount:
        """This mount with each named plugin's deprecated uses, and each lockstep one marked."""
        if not uses and not lockstep:
            return self
        plugins = tuple(
            plugin.model_copy(
                update={"uses": uses.get(plugin.name, ()), "lockstep": plugin.name in lockstep}
            )
            if plugin.name in uses or plugin.name in lockstep
            else plugin
            for plugin in self.declaration.plugins
        )
        return replace(self, declaration=self.declaration.model_copy(update={"plugins": plugins}))

    def command(self, decl: CommandDecl) -> type[Command[Any]]:
        """The class ``decl`` was read from, importing its plugin's class.

        A generated command (``derive``) shares its target with every other one
        of its name, so the words, never the target, say which class runs.
        """
        name = decl.path[0]
        if name not in self._found:
            self._found[name] = self._commands(name)
        return self._found[name][decl.path]

    def held(self, name: str, kind: str) -> tuple[tuple[BlockDecl, Any], ...]:
        """Each block of ``kind`` plugin ``name``'s class holds, beside its declaration.

        The class is imported only when its declaration lists one.
        """
        declared = [b for b in self.declaration.plugin(name).blocks if b.block == kind]
        if not declared:
            return ()
        held = held_by(self.plugins[name])
        return tuple(
            (
                decl,
                held[decl.attribute]
                if decl.part is None
                else getattr(held[decl.attribute], decl.part),
            )
            for decl in declared
        )

    def _commands(self, name: str) -> Mapping[tuple[str, ...], type[Command[Any]]]:
        """Plugin ``name``'s commands by their words: its declaration walked beside its class."""
        found: dict[tuple[str, ...], type[Command[Any]]] = {}

        def walk(decls: Sequence[CommandDecl | GroupDecl], nodes: Sequence[object]) -> None:
            # A composed plugin had no problem, so every node has its declaration.
            for decl, node in zip(decls, nodes, strict=True):
                if isinstance(decl, GroupDecl) and _is_group(node):
                    if decl.runs is not None and _is_command(node.runs):
                        found[decl.runs.path] = node.runs
                    walk(decl.commands, node.commands)
                elif isinstance(decl, CommandDecl) and _is_command(node):
                    found[decl.path] = node

        plugin, cls = self.declaration.plugin(name), self.plugins[name]
        walk(plugin.commands, cls.commands)
        if plugin.runs is not None and _is_command(cls.runs):
            found[plugin.runs.path] = cls.runs
        return found

    @cached_property
    def kinds(self) -> Mapping[str, type[BaseModel]]:
        """Every record kind the declaration gives and its model."""
        found: dict[str, type[BaseModel]] = {}
        for kind in self.declaration.kinds:
            try:
                cls = resolve_target(kind.target)
            except Exception:
                continue
            if _is_model(cls):
                found[kind.kind] = cls
        return found

    def kind_of(self, model: type[BaseModel]) -> str | None:
        """The declared kind of ``model``, if a plugin prints or reads it."""
        target = target_of(model)
        return next((k.kind for k in self.declaration.kinds if k.target == target), None)


class _Loaded[V](Mapping[str, V]):
    """A value per plugin name, computed by ``load`` on first read and kept."""

    def __init__(self, names: Sequence[str], load: Callable[[str], V], known: dict[str, V]) -> None:
        self._names = tuple(names)
        self._load = load
        self._known = known

    def __getitem__(self, name: str) -> V:
        if name not in self._known:
            if name not in self._names:
                raise KeyError(name)
            self._known[name] = self._load(name)
        return self._known[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)


def _plugin_class(declaration: Declaration, name: str) -> type[Plugin]:
    """Plugin ``name``'s class, imported from its entry point's target."""
    target = declaration.plugin(name).target
    cls = resolve_target(target)
    if not (isinstance(cls, type) and issubclass(cls, Plugin)):
        from untaped.core.commands.doctor import Check  # noqa: PLC0415 - core imports the runtime

        doctor = declaration.spell(Check.spelled())
        raise TypeError(f"{target} is no longer a plugin class; run `{doctor}`")
    return cls


def _settings_model(
    declaration: Declaration, plugins: Mapping[str, type[Plugin]], name: str
) -> type[BaseModel]:
    """Plugin ``name``'s settings model: its own module only, else through the plugin class.

    A model the class reaches but no module names (one defined in a function)
    is read from the class, which imports it.
    """
    try:
        model = resolve_target(declaration.plugin(name).settings)
    except Exception:
        model = None
    return model if _is_model(model) else plugins[name].settings


def _is_group(obj: object) -> TypeGuard[type[CommandGroup]]:
    return isinstance(obj, type) and issubclass(obj, CommandGroup)


def _is_command(obj: object) -> TypeGuard[type[Command[Any]]]:
    return isinstance(obj, type) and issubclass(obj, Command)


def _is_model(obj: object) -> TypeGuard[type[BaseModel]]:
    return isinstance(obj, type) and issubclass(obj, BaseModel)


def compose_plugins(entries: Sequence[PluginEntry], *, taken: Iterable[str] = ()) -> Mount:
    """Compose the plugin classes of ``entries`` (each a :class:`Plugin` subclass) in one walk.

    ``taken`` are the names no plugin may have (:func:`untaped.runtime.composition.compose`).
    """
    from untaped.runtime.composition import compose  # noqa: PLC0415 - a start reads the cache

    declaration = compose(entries, taken=taken)
    by_name = {entry.name: cast("type[Plugin]", entry.plugin) for entry in entries}
    return Mount.of(
        declaration, {plugin.name: by_name[plugin.name] for plugin in declaration.plugins}
    )


# --- the command line ----------------------------------------------------------


def build_app(mount: Mount, name: str) -> App:
    """The Cyclopts app of plugin ``name``: its groups and commands, from the declaration."""
    plugin = mount.declaration.plugin(name)
    app = App(name=name, help=_node_help(plugin.doc, plugin.runs))
    docs_footer(app, f"untaped docs {name}")
    add_commands(app, mount, name)
    if plugin.runs is not None:
        app.default(_command(mount, plugin.runs))
        app.usage = _runs_usage(mount, plugin.runs)
    return app


def add_commands(app: App, mount: Mount, name: str) -> None:
    """Add plugin ``name``'s groups and commands to ``app``: its own, or the root for core's."""
    _add(app, mount, mount.declaration.plugin(name).commands)


def _add(app: App, mount: Mount, nodes: Sequence[CommandDecl | GroupDecl]) -> None:
    for node in nodes:
        if isinstance(node, GroupDecl):
            sub = App(name=node.name, help=_node_help(node.doc, node.runs))
            docs_footer(sub, _docs_address(node))
            mark = stability_mark(node.stability)
            if mark is not None:
                mark_app(sub, mark, source="own")
            _add(sub, mount, node.commands)
            if node.runs is not None:
                sub.default(_command(mount, node.runs))
                sub.usage = _runs_usage(mount, node.runs)
            app.command(sub)
            continue
        app.command(_command(mount, node), name=node.name, help=help_text(node.doc))
        app[node.name].usage = mount.declaration.usage(node)  # Cyclopts names no optional argument
        docs_footer(app[node.name], _docs_address(node))
        for alias in node.aliases:
            deprecated_alias(app, alias.name, node.name, removed_in=alias.removed_in)


def _runs_usage(mount: Mount, runs: CommandDecl) -> str:
    """A group's usage when its own words run a command: that command's, then its commands'."""
    words = " ".join(("untaped", *mount.declaration.words(runs)))
    return f"{mount.declaration.usage(runs)}\n       {words} COMMAND ..."


def _docs_address(node: CommandDecl | GroupDecl) -> str:
    """The ``untaped docs`` address of a command's or group's page."""
    return " ".join(("untaped docs", node.path[0], "commands", *node.path[1:]))


def _node_help(doc: str, runs: CommandDecl | None) -> str:
    """A node's help: its own words, then those of the command it runs.

    The node's first line is what its parent's command list shows; its page
    goes on with the runner's summary, body and examples.
    """
    return doc if runs is None or not runs.doc else f"{doc}\n\n{help_text(runs.doc)}"


#: An ``Examples`` section's heading: NumPy's underlined one, or Google's with a colon.
_EXAMPLES_HEADING = re.compile(r"^Examples(?::\n|\n-+\n)", re.MULTILINE)


def help_text(doc: str) -> str:
    """A command's docstring for ``--help``: its first example closes the body.

    Help leaves a docstring's ``Examples`` section out (its docs page prints
    it whole), so its first ``$`` command, in a ``console`` fence or bare,
    becomes one ``Example:`` line above the options. Read by line rather
    than through :mod:`untaped.runtime.command_lines`, which root ``--help``
    doesn't import; one continued over several lines is left to the page.
    """
    heading = _EXAMPLES_HEADING.search(doc)
    if heading is None:
        return doc
    lines = (line.strip() for line in doc[heading.end() :].splitlines())
    found = next((line.removeprefix("$ ").strip() for line in lines if line.startswith("$ ")), "")
    if not found or "`" in found or found.endswith("\\"):
        return doc
    start = heading.start()
    return f"{doc[:start]}Example: `{found}`\n\n{doc[start:]}"


_TOKENS: Mapping[str, type] = {"str": str, "int": int, "float": float, "bool": bool}


def _command(mount: Mount, decl: CommandDecl) -> Callable[..., None]:
    """The generated Cyclopts command for ``decl``: one parameter per option, in order."""
    panels: dict[str, Group] = {}
    positionals: list[inspect.Parameter] = []
    flags: list[inspect.Parameter] = []
    options: dict[str, OptionDecl] = {}
    for index, option in enumerate(decl.options):
        name = f"_{index}"
        options[name] = option
        panel = panels.setdefault(option.panel, Group(option.panel, sort_key=len(panels)))
        annotation, default = _parameter(option, panel)
        kind = (
            inspect.Parameter.POSITIONAL_ONLY
            if option.positional
            else inspect.Parameter.KEYWORD_ONLY
        )
        target = positionals if option.positional else flags
        target.append(inspect.Parameter(name, kind, annotation=annotation, default=default))
    signature = inspect.Signature([*positionals, *flags])

    def command(*args: object, **kwargs: object) -> None:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        given = [(options[name], value) for name, value in bound.arguments.items()]
        _dispatch(mount, decl, given)

    command.__signature__ = signature  # type: ignore[attr-defined]
    command.__annotations__ = {p.name: p.annotation for p in signature.parameters.values()}
    command.__name__ = command.__qualname__ = decl.name.replace("-", "_")
    command.__doc__ = decl.doc
    setattr(command, _DECLARED_ATTR, decl)
    mark = stability_mark(decl.stability)
    return mark(command) if mark is not None else command


_DECLARED_ATTR = "__untaped_declared__"


def declared(func: object) -> CommandDecl | None:
    """The declaration the mount made ``func`` from; ``None`` for any other command."""
    found = getattr(func, _DECLARED_ATTR, None)
    return found if isinstance(found, CommandDecl) else None


def repairs_at(app: App) -> bool | None:
    """Whether the command ``app`` parses to repairs the setup (``repairs = True``).

    A group without a command of its own (its help, a bad flag) repairs when
    every command in it does. ``None`` when ``app`` is no declared command or
    group.
    """
    decl = declared(app.default_command)
    if decl is not None:
        return decl.repairs
    marks: list[bool] = []
    for name in app:
        if name.startswith("-"):
            continue
        mark = repairs_at(app[name])
        if mark is None:
            return None
        marks.append(mark)
    return all(marks) if marks else None


def is_declared(func: object) -> bool:
    """Whether ``func`` is a command the mount made from a plugin class's declaration."""
    return declared(func) is not None


def _parameter(option: OptionDecl, panel: Group) -> tuple[object, object]:
    """The annotation and default of the parameter standing for ``option``."""
    value: Any = _TOKENS[option.token.removeprefix("list[").removesuffix("]")]
    if option.choices:
        choices = (
            tuple(int(choice) for choice in option.choices) if value is int else option.choices
        )
        value = Literal[choices]
    if option.token.startswith("list["):
        value = list[value]
    settings: dict[str, Any] = {
        "help": option.help,
        "group": panel,
        # ``-`` is a value for an option that reads stdin with it
        "allow_leading_hyphen": option.allow_hyphen or option.or_stdin,
    }
    metadata: list[object] = []
    if option.positional:
        settings["name"] = option.metavar
    else:
        settings["name"] = tuple(n for n in (option.flag, option.short) if n is not None)
        settings["negative"] = (option.negative,) if option.negative else ()
        if option.token.startswith("list["):
            # one value per flag, as `--case a --case b`, so a positional after it stays one
            settings["consume_multiple"] = False
        mark = stability_mark(option.stability)
        if isinstance(mark, Deprecated):
            settings["group"] = DEPRECATED_OPTIONS
            metadata.append(mark)
    if option.flag == "--format":
        # only a table default offering every core format follows the user's
        follows = follows_user_format(option.choices, option.default or "table")
        settings["show_default"] = format_default if follows else True
        return Annotated[value, Parameter(**settings), *metadata], option.default or "table"
    if option.required and option.block is None:
        return Annotated[value, Parameter(**settings), *metadata], inspect.Parameter.empty
    shown = option.default is not None and option.default is not False
    shown = shown and option.default not in ([], "")
    settings["show_default"] = DeclaredDefault(option.default) if shown else False
    return Annotated[value | None, Parameter(**settings), *metadata], None


@dataclass(frozen=True, eq=False)  # hashable whatever the default holds
class DeclaredDefault:
    """An option's declared default, as help shows it; the parser's default stays ``None``.

    The flag's value is ``None`` when not given, so the filler tells a given
    flag from its default; the surface reader reads the default from here.
    """

    value: object

    def __call__(self, _value: object) -> str:
        if isinstance(self.value, list):
            return ", ".join(str(each) for each in self.value)
        return str(self.value)


def stability_mark(stability: StabilityDecl | None) -> Stability | None:
    """The mark a declared stability stands for, as the marks machinery reads it."""
    if stability is None:
        return None
    if stability.stability == "experimental":
        return experimental
    return deprecated(removed_in=stability.removed_in, replacement=stability.replacement)


# --- dispatch ------------------------------------------------------------------


def _dispatch(mount: Mount, decl: CommandDecl, given: Sequence[tuple[OptionDecl, object]]) -> None:
    """Build the command from the tokens given, run it under the run, print what it returns."""
    from untaped.runtime.run import current_or_built  # noqa: PLC0415 - a start runs no command

    with report_errors():
        cls = mount.command(decl)
        with current_or_built(mount.declaration, mount.settings, mount.plugins) as run:
            command = _instance(mount, decl, cls, given)
            dispatched_now = _DISPATCHED.get()
            if dispatched_now is not None:
                dispatched_now.append(Dispatched(decl, run, dry_run=_dry_run(decl, command)))
            _ran(mount, decl, command)


@dataclass(frozen=True)
class Dispatched:
    """A declared command the parser dispatched: what core's checks after it read."""

    decl: CommandDecl
    run: Run
    #: ``--dry-run`` was passed to its ``Confirm`` or ``DryRun``.
    dry_run: bool

    @property
    def preview(self) -> bool:
        """It only previewed: ``--dry-run``, or a ``Confirm.as_dry_run()`` during ``run``."""
        return self.dry_run or self.run.notes.preview


_DISPATCHED: ContextVar[list[Dispatched] | None] = ContextVar(
    "untaped_mount_dispatched", default=None
)


@contextmanager
def dispatching() -> Iterator[list[Dispatched]]:
    """Record each declared command dispatched in the block, before it runs."""
    seen: list[Dispatched] = []
    token = _DISPATCHED.set(seen)
    try:
        yield seen
    finally:
        _DISPATCHED.reset(token)


def _dry_run(decl: CommandDecl, command: Command[Any]) -> bool:
    """Whether ``command``'s ``Confirm`` or ``DryRun`` was given ``--dry-run``."""
    for option in decl.options:
        if option.block is None:
            continue
        block = _at(command, option.field)
        if (isinstance(block, Confirm) and block.dry_run) or (isinstance(block, DryRun) and block):
            return True
    return False


def _at(command: Command[Any], path: str) -> object:
    """The value at ``path`` (``controls.confirm``); ``None`` past a bundle nobody built."""
    value: object = command
    for part in path.split("."):
        value = getattr(value, part, None)
    return value


@dataclass
class Printed:
    """What one dispatched command printed: its rows as objects, or its line."""

    decl: CommandDecl
    #: The format its ``Output`` printed in; ``None`` for a command without one.
    format: str | None
    rows: list[BaseModel] = field(default_factory=list)
    text: str | None = None


_WATCHING: ContextVar[list[Printed] | None] = ContextVar("untaped_mount_watching", default=None)


@contextmanager
def watching() -> Iterator[list[Printed]]:
    """Record what each command dispatched in the block printed (a test's ``.cli``)."""
    seen: list[Printed] = []
    token = _WATCHING.set(seen)
    try:
        yield seen
    finally:
        _WATCHING.reset(token)


def run_built(
    mount: Mount,
    decl: CommandDecl,
    command: Command[Any],
    flags: Mapping[str, Mapping[str, object]],
) -> Printed:
    """Run a command built outside the parser, its core fields filled from ``flags``, and print.

    ``flags`` gives each core field's flags by field path (``{"output":
    {"--format": "json"}}``); an optional bundle holding a core field is
    built around it, as the parser builds it. Errors propagate: the
    caller reports them. It runs under the current run, or one built for it.
    """
    from untaped.runtime.run import current_or_built  # noqa: PLC0415 - a start runs no command

    with current_or_built(mount.declaration, mount.settings, mount.plugins):
        return _ran(mount, decl, _refilled(mount, decl, command, flags))


def _ran(mount: Mount, decl: CommandDecl, command: Command[Any]) -> Printed:
    """Run ``command`` under the current run, print what it returns, and say what it printed."""
    printed = Printed(decl=decl, format=_format_of(decl, command))
    if printed.format is not None:
        _output(decl, command)._check_named()
    watching_now = _WATCHING.get()
    if watching_now is not None:
        watching_now.append(printed)
    _print(mount, decl, command, command.run(), printed)
    return printed


def _format_of(decl: CommandDecl, command: Command[Any]) -> str | None:
    if not any(option.block == "output" for option in decl.options):
        return None
    return _output(decl, command).format


def _refilled(
    mount: Mount,
    decl: CommandDecl,
    command: Command[Any],
    flags: Mapping[str, Mapping[str, object]],
) -> Command[Any]:
    """``command`` with each core field at a path in ``flags`` filled from its flags.

    An optional bundle nobody built is built around its core field, as the
    parser builds it; one that needs more is a usage error.
    """
    tree: dict[str, Any] = {}
    for path, given in flags.items():
        *bundles, last = path.split(".")
        node = tree
        for part in bundles:
            node = node.setdefault(part, {})
        node[last] = _Given(given)
    return cast("Command[Any]", _refill(mount, decl, command, tree))


@dataclass(frozen=True)
class _Given:
    """The flags given to one core field, a leaf of ``_refilled``'s tree."""

    flags: Mapping[str, object]


def _refill(
    mount: Mount, decl: CommandDecl, holder: BaseModel | type[BaseModel], tree: dict[str, Any]
) -> BaseModel:
    """``holder`` with each core field in ``tree`` filled; a bundle is built once from them all."""
    cls = holder if isinstance(holder, type) else type(holder)
    values: dict[str, object] = {}
    for part, node in tree.items():
        info = cls.model_fields[part]
        current = getattr(holder, part) if isinstance(holder, BaseModel) else info.default
        if isinstance(node, _Given):
            values[part] = _filled(mount, decl, info, node.flags, current)
        elif isinstance(current, BaseModel):
            values[part] = _refill(mount, decl, current, node)
        else:
            values[part] = _refill(mount, decl, _bundle_model(info.annotation), node)
    if isinstance(holder, BaseModel):
        # validated again, so a validator reading a core field (a command naming its
        # columns) sees the filled one, as a parsed command's does
        kept = {name: getattr(holder, name) for name in cls.model_fields}
        given = {**kept, **values}
        return cls.model_validate({_keys(cls, name)[0]: v for name, v in given.items()})
    try:
        return holder.model_validate({_keys(holder, part)[0]: v for part, v in values.items()})
    except ValidationError as exc:
        # the bundle's own fields are no flags of this command
        raise UsageError(first_validation_error(exc)) from exc


def _instance(
    mount: Mount,
    decl: CommandDecl,
    cls: type[Command[Any]],
    given: Sequence[tuple[OptionDecl, object]],
) -> Command[Any]:
    """The command ``cls`` validated from what was given; a bad value is exit 2 naming its flag."""
    data: dict[str, Any] = {}
    blocks: defaultdict[str, dict[str, object]] = defaultdict(dict)
    piped = any(option.block == Stdin.field_kind and value for option, value in given)
    dashes = [
        option
        for option, value in given
        if option.block is None
        and option.or_stdin
        and (value == "-" or (isinstance(value, list) and "-" in value))
    ]
    if len(dashes) > 1:
        names = " and ".join(option.flag or option.metavar for option in dashes)
        raise UsageError(f"{names} each give -, but only one can read stdin")
    for option, value in given:
        if option.block is not None:
            blocks[option.field][option.flag or ""] = value
        elif value is not None:
            if option in dashes:
                _check_dash(option, piped=piped)
                if _value_type(cls, option.field) is str:
                    value = _piped_text(option)
            _put(data, cls, option.field, value)
    for path, flags in blocks.items():
        info = _field(cls, path)
        _put(data, cls, path, _filled(mount, decl, info, flags, info.default))
    # outermost first: a required bundle inside an optional one nobody used stays unbuilt
    for path in _bundles(decl):
        parent = path.rpartition(".")[0]
        if parent and _get(data, cls, parent) is None:
            continue
        if _get(data, cls, path) is None and _field(cls, path).is_required():
            _put(data, cls, path, {})
    try:
        command = cls.model_validate(data)
    except ValidationError as exc:
        raise UsageError(_usage(decl, cls, exc)) from exc
    _check_files(decl, command)
    return command


def _check_files(decl: CommandDecl, command: BaseModel) -> None:
    """Refuse a ``File[M]`` the command reads whose path names nothing (exit 2)."""
    for option in decl.options:
        if not option.reads_file:
            continue
        value: object = command
        for part in option.field.split("."):
            value = getattr(value, part, None)
        files = value if isinstance(value, list | tuple) else [value]
        for each in files:
            if isinstance(each, File) and not each.path.exists():
                raise UsageError(f"{option.flag or option.metavar}: file not found: {each.path}")


def _filled(
    mount: Mount,
    decl: CommandDecl,
    info: FieldInfo,
    flags: Mapping[str, object],
    current: object,
) -> FieldBlock:
    """The core field ``info`` declares, filled by itself from its flags for this invocation.

    ``current`` is the field's value before (its default, or a built
    command's): it configures the block.
    """
    block = field_block(info.annotation)
    assert block is not None  # the declaration's block options come from core fields
    default = current if isinstance(current, block) else block()
    call = Invocation(
        words=("untaped", *mount.declaration.words(decl)),
        annotation=info.annotation,
        kinds=lambda: mount.kinds,
    )
    return default._fill(flags, call)


def _field(cls: type[BaseModel], path: str) -> FieldInfo:
    """The field at ``path`` (``selection.names``) of ``cls``, through its bundles."""
    model, last = _owner(cls, path)
    return model.model_fields[last]


def _owner(cls: type[BaseModel], path: str) -> tuple[type[BaseModel], str]:
    """The bundle model holding the field at ``path``, and the field's name."""
    model: type[BaseModel] = cls
    *bundles, last = path.split(".")
    for name in bundles:
        model = _bundle_model(model.model_fields[name].annotation)
    return model, last


def _bundle_model(annotation: object) -> type[BaseModel]:
    if _is_model(annotation):
        return annotation
    for arg in get_args(annotation):
        if _is_model(arg):
            return arg
    raise TypeError(f"{annotation!r} is not a bundle")


def _check_dash(option: OptionDecl, *, piped: bool) -> None:
    """Refuse a ``-`` that can't read stdin: with ``--stdin``'s rows, or from a terminal.

    A ``TextOrStdin`` value is read here; a ``PathOrStdin`` keeps ``-`` for
    its command to read (:func:`~untaped.sdk.read_stdin_text`).
    """
    from untaped.sdk._streams import stream_is_tty  # noqa: PLC0415 - a dash only

    name = option.flag or option.metavar
    if piped:  # one stdin: the rows or this text, never both
        raise UsageError(f"{name}: - reads stdin, so it can't be combined with --stdin")
    if stream_is_tty(sys.stdin):  # a terminal: never a wait for typing
        raise UsageError(f"{name}: - reads stdin; pipe it")


def _piped_text(option: OptionDecl) -> str:
    """The text a ``TextOrStdin`` ``-`` reads; an empty pipe is a usage error, as no value."""
    text = read_stdin_text()
    if not text:
        raise UsageError(f"{option.flag or option.metavar}: - reads stdin, but nothing was piped")
    return text


def _value_type(cls: type[BaseModel], path: str) -> object:
    """The value type of the field at ``path``, ``Annotated`` and ``| None`` peeled."""
    annotation: object = _field(cls, path).annotation
    while True:
        if get_origin(annotation) is typing.Annotated:
            annotation = get_args(annotation)[0]
        elif get_origin(annotation) in (typing.Union, types.UnionType):
            members = [arg for arg in get_args(annotation) if arg is not type(None)]
            if len(members) != 1:
                return annotation
            annotation = members[0]
        else:
            return annotation


def _bundles(decl: CommandDecl) -> list[str]:
    """Every bundle path the options sit under, outermost first."""
    paths: dict[str, None] = {}
    for option in decl.options:
        parts = option.field.split(".")[:-1]
        for end in range(1, len(parts) + 1):
            paths[".".join(parts[:end])] = None
    return list(paths)


def _keys(cls: type[BaseModel], path: str) -> list[str]:
    """The data keys of the field at ``path``: each step's validation alias or alias, if any."""
    keys: list[str] = []
    parts = path.split(".")
    for end in range(len(parts)):
        model, name = _owner(cls, ".".join(parts[: end + 1]))
        info = model.model_fields[name]
        alias = info.validation_alias if isinstance(info.validation_alias, str) else info.alias
        keys.append(alias or name)
    return keys


def _put(data: dict[str, Any], cls: type[BaseModel], path: str, value: object) -> None:
    *bundles, last = _keys(cls, path)
    for key in bundles:
        data = data.setdefault(key, {})
    data[last] = value


def _get(data: Mapping[str, Any], cls: type[BaseModel], path: str) -> object:
    current: object = data
    for key in _keys(cls, path):
        if not isinstance(current, Mapping) or key not in current:
            return None
        current = current[key]
    return current


def _usage(decl: CommandDecl, cls: type[BaseModel], exc: ValidationError) -> str:
    """A validation error as the flag or argument it is about, and what is wrong."""
    error = exc.errors()[0]
    loc = [str(part) for part in error.get("loc", ()) if not isinstance(part, int)]
    option = next((o for o in decl.options if o.block is None and _keys(cls, o.field) == loc), None)
    if option is None:
        return first_validation_error(exc)
    message = str(error.get("msg", "invalid value")).removeprefix("Value error, ")
    return f"{option.flag or option.metavar}: {message}"


# --- printing --------------------------------------------------------------------


def _print(
    mount: Mount, decl: CommandDecl, command: Command[Any], result: object, printed: Printed
) -> None:
    """Print what ``run`` returned, as its return type declares, keeping it in ``printed``."""
    if decl.returns == "nothing" or result is None:
        return
    if decl.returns in ("line", "line-or-none"):
        printed.text = str(result)
        note_printed()
        print(result)
        return
    if isinstance(result, BaseModel):
        printed.rows.append(result)
        _print_rows(mount, decl, command, result)
        return
    if decl.streams:
        _print_stream(mount, decl, command, cast("Iterable[BaseModel]", result), printed)
        return
    rows = printed.rows
    try:
        rows.extend(cast("Iterable[BaseModel]", result))
    except UntapedError as exc:  # ``raise Failed()`` after the rows: they are printed first
        if rows or isinstance(exc, Failed | Matched):  # ``[]`` in JSON: the run finished
            _print_rows(mount, decl, command, rows)
        raise
    _print_rows(mount, decl, command, rows)


def _print_stream(
    mount: Mount,
    decl: CommandDecl,
    command: Command[Any],
    rows: Iterable[BaseModel],
    printed: Printed,
) -> None:
    """Print each row as ``run`` yields it (``Output(stream=True)``), keeping it in ``printed``.

    ``--columns ?`` lists the columns without running the stream.
    """
    output = _output(decl, command)
    if output.requested == ["?"]:
        output._print([], kind=decl.output)
        return
    stream = _Stream(output)
    for row in rows:
        printed.rows.append(row)
        stream.row(row, kind=mount.kind_of(type(row)) or decl.output)


def _print_rows(
    mount: Mount, decl: CommandDecl, command: Command[Any], records: BaseModel | list[BaseModel]
) -> None:
    rows = [records] if isinstance(records, BaseModel) else records
    # a row of a subclass no plugin declares is the command's kind
    kinds = {mount.kind_of(type(row)) or decl.output for row in rows} or {decl.output}
    _output(decl, command)._print(records, kind=kinds.pop() if len(kinds) == 1 else None)


def _output(decl: CommandDecl, command: Command[Any]) -> Output[Any]:
    """The ``Output`` core filled on ``command``."""
    path = next(option.field for option in decl.options if option.block == "output")
    value: object = command
    for name in path.split("."):
        value = getattr(value, name)
    if not isinstance(value, Output):
        raise TypeError(f"{decl.target} has no filled Output at {path}")
    return value


__all__ = [
    "Dispatched",
    "Mount",
    "Printed",
    "add_commands",
    "build_app",
    "compose_plugins",
    "declared",
    "dispatching",
    "is_declared",
    "repairs_at",
    "run_built",
    "watching",
]
