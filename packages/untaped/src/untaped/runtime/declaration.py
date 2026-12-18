"""The declaration: one plain model of every composed plugin, what core renders everything from.

:func:`untaped.runtime.composition.compose` builds it by walking the plugin
classes once. Every reader (help, ``untaped docs``, schemas, the surface
snapshot, the parser) reads this model and never a plugin class, so showing
help or docs needs no plugin import. Classes are named by their targets
(``module:Qualname``), which a run imports only to run that code.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, JsonValue

if TYPE_CHECKING:
    from untaped.sdk.plugin import SpelledCommand


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class StabilityDecl(_Frozen):
    """A stability mark on a plugin, group, command or field."""

    stability: Literal["experimental", "deprecated"]
    removed_in: int | None = None
    #: What help and the warning name instead: a command line, a setting key or prose.
    replacement: str | None = None
    #: The command class ``replacement`` was spelled from, when the mark named one.
    replaced_by: str | None = None


class OptionDecl(_Frozen):
    """One argument or flag of a command line, with what the parser and help need of it."""

    #: The field's path in the command: ``names``, or ``selection.names`` inside a bundle.
    field: str
    #: ``--timeout``; ``None`` for an argument.
    flag: str | None
    #: What help shows for the value: ``NAMES``, ``TIMEOUT``.
    metavar: str
    positional: bool = False
    #: The token shape the parser converts to: ``str``, ``int``, ``float``, ``bool``,
    #: ``list[str]``...
    token: str
    choices: tuple[str, ...] = ()
    negative: str | None = None
    short: str | None = None
    #: It must be given: its field is required, and so is every bundle around it.
    required: bool = False
    default: JsonValue = None
    help: str
    #: The help panel: ``Options`` for the command's own, a bundle's class name, or a block's.
    panel: str = "Options"
    #: The core-filled field this option belongs to (``output``, ``confirm``...), if any.
    block: str | None = None
    allow_hyphen: bool = False
    #: ``-`` reads the value from stdin (``TextOrStdin``, ``PathOrStdin``).
    or_stdin: bool = False
    #: A ``File[M]`` the command reads, not ``Written``: core checks its paths exist.
    reads_file: bool = False
    stability: StabilityDecl | None = None

    @property
    def shown(self) -> bool:
        """Whether ``--help`` lists it without ``--deprecated``."""
        return self.stability is None or self.stability.stability != "deprecated"

    @property
    def argument(self) -> str:
        """An argument's name as usage and pages write it: ``PATHS...`` for a list."""
        return self.metavar + ("..." if self.token.startswith("list[") else "")


class AliasDecl(_Frozen):
    """An old spelling of a renamed command, which still works and warns until its removal."""

    name: str
    removed_in: int | None = None


#: What ``run``'s return type says the command prints.
type Returns = Literal[
    "rows", "record", "rows-or-record", "record-or-none", "line", "line-or-none", "nothing"
]


class CommandDecl(_Frozen):
    """One command: its words, options, prose and what it reads and prints."""

    node: Literal["command"] = "command"
    name: str
    #: The command's words under ``untaped``: ``("hello", "say")``.
    path: tuple[str, ...]
    target: str
    summary: str
    doc: str
    #: The section of the settings it reads (``Command[S]``), or ``None``.
    settings: str | None = None
    options: tuple[OptionDecl, ...] = ()
    returns: Returns
    #: The kind of the records it prints (``Output[R]``).
    output: str | None = None
    formats: tuple[str, ...] = ()
    #: ``Output(stream=True)``: each row prints as it comes (json one object per line).
    streams: bool = False
    #: The targets of the models ``--stdin`` accepts (``Stdin[R]``).
    stdin: tuple[str, ...] = ()
    #: The contract whose bridge ``Stdin(via=)`` reads its providers' own rows through.
    stdin_via: str | None = None
    #: That bridge's method name (``to_repo``, or a record bridge's, ``to_selector``).
    stdin_via_bridge: str | None = None
    #: The kinds of the documents it reads and writes (``File[M]``).
    inputs: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    #: The targets of the bundles and enums whose docstrings are guides it links "Read first".
    guides: tuple[str, ...] = ()
    asks_first: bool = False
    stability: StabilityDecl | None = None
    aliases: tuple[AliasDecl, ...] = ()
    #: ``repairs = True``: it runs under a bad ``UNTAPED_FORMAT`` and skips the skills check.
    repairs: bool = False


class GroupDecl(_Frozen):
    """A command group: its prose and its children."""

    node: Literal["group"] = "group"
    name: str
    path: tuple[str, ...]
    target: str
    summary: str
    doc: str
    stability: StabilityDecl | None = None
    commands: tuple[CommandDecl | GroupDecl, ...] = ()
    #: The command the group's own words run (``runs = Check``).
    runs: CommandDecl | None = None


class CacheDecl(_Frozen):
    """What a cache's setting reads of it: its label, declared max age and old keys.

    The settings section is composed from it at every start, so reading the
    settings never imports the plugin class holding the cache.
    """

    label: str
    #: The declared max age in seconds; ``None`` for a version-only cache, which has no setting.
    max_age_seconds: int | None
    renamed_from: tuple[str, ...] = ()
    removed_in: int | None = None


class AdapterDecl(_Frozen):
    """One adapter of a server API: the servers it serves, how, and what its tests recorded."""

    #: The class name: what the surface line and the deprecation warning's id name.
    name: str
    #: Its docstring's first line, the servers it serves
    #: (``GitHub Enterprise Server 3.9 and later``).
    summary: str
    #: The rest of its docstring: how it talks to them.
    doc: str = ""
    #: The versions its tests ran against, as the version type writes them.
    recorded: tuple[str, ...] = ()
    #: Its own mark; a deprecation's replacement is the replacing adapter's class name.
    stability: StabilityDecl | None = None


class ServerApiDecl(_Frozen):
    """What a server API's readers (the plugin's page, the surface) need of it."""

    #: The override setting's key inside the plugin's section (``server_version``).
    override: str
    #: The server URL setting's key inside the plugin's section (``server.url``).
    url: str
    #: ``detect``'s docstring: what it asks the server.
    detect: str = ""
    #: The adapters, in the order core tries them.
    adapters: tuple[AdapterDecl, ...] = ()
    #: The block's own mark (``experimental`` while the SDK's server API is).
    stability: StabilityDecl | None = None


class BlockDecl(_Frozen):
    """A block a plugin class holds, under the name derived from its attribute."""

    #: The kind of block (``cache``, ``stub-skill``...).
    block: str
    attribute: str
    #: The derived name: the attribute, or its kebab case for ids (``repo-store``).
    name: str
    #: The module that created the block, which the plugin's import loads.
    module: str
    #: For a part of the block at ``attribute``, the attribute of that block holding it
    #: (``cache``: a server API's detection cache); ``None`` for a block held itself.
    part: str | None = None
    #: A cache's setting; ``None`` for any other block.
    cache: CacheDecl | None = None
    #: A server API's adapters and settings; ``None`` for any other block.
    server_api: ServerApiDecl | None = None
    #: A numbered ``Dir``'s layout (the oldest its code opens): what references name.
    layout: int | None = None
    #: Whether a ``Dir`` declares ``items=``: things holders (projects) hold.
    items: bool = False
    #: A ``Dir``'s ``at=`` setting, its key inside the plugin's section (``store_dir``):
    #: the setting that places it, which only the home's base sets.
    at: str | None = None
    #: The target of the command marked ``removes =`` these state rows, if one is.
    removed_by: str | None = None
    #: The remover's flag taking the row's key (``--id``); ``None``: its positional does.
    removed_with: str | None = None


class FieldDecl(_Frozen):
    """One field of a model, as a page writes it: its key, type and description.

    ``fields`` are the fields of the model it holds (``cases`` holds cases),
    which a page shows as the next level's table; a model met again inside
    itself holds none.
    """

    name: str
    #: The type in a reader's words: ``text``, ``list of case``, ```a`, `b`, or null``.
    type: str
    required: bool = False
    default: JsonValue = None
    description: str = ""
    #: How a key under it is spelled for its own table: ``[]`` a list item, ``.NAME`` a map value.
    holds: Literal["", "[]", ".NAME"] = ""
    fields: tuple[FieldDecl, ...] = ()


class KindDecl(_Frozen):
    """A record kind, ``<plugin>.<snake_case of the class>``, of the plugin that prints it.

    Its prose and fields are the model's, so its page imports no plugin module.
    """

    kind: str
    target: str
    plugin: str
    summary: str = ""
    doc: str = ""
    fields: tuple[FieldDecl, ...] = ()


class GuideDecl(_Frozen):
    """A guide: the docstring of a bundle or an enum a plugin's commands take.

    ``plugin`` is the plugin whose package defines the class, which the page
    lives under (``untaped docs PLUGIN guides NAME``).
    """

    target: str
    plugin: str
    #: The address word: the class name in kebab case (``source-ref``).
    name: str
    summary: str
    doc: str
    #: A bundle's options, as its first command declares them.
    options: tuple[OptionDecl, ...] = ()
    #: An enum's choices.
    choices: tuple[str, ...] = ()


class MethodDecl(_Frozen):
    """One method of a contract, as its extension point's page lists it."""

    name: str
    #: ``books() -> list[Book]``.
    signature: str
    summary: str = ""
    #: A provider must define it (it is abstract on the contract).
    required: bool = False


class TypeDecl(_Frozen):
    """A model an extension point's methods take or return, as its page lists it."""

    #: The class name, as the methods' signatures spell it.
    name: str
    summary: str = ""
    #: Its kind, when a command reads or prints it too.
    kind: str | None = None
    fields: tuple[FieldDecl, ...] = ()


class PointDecl(_Frozen):
    """An extension point: a contract a plugin ``offers``, with what filling it takes."""

    target: str
    #: The address word: the contract class in kebab case (``book-source``).
    name: str
    summary: str
    doc: str
    stability: StabilityDecl | None = None
    methods: tuple[MethodDecl, ...] = ()
    #: The contract's own model (``T``'s default) first, then each model a method names.
    types: tuple[TypeDecl, ...] = ()


class FillDecl(_Frozen):
    """A provider class a plugin fills another plugin's contract with (``fills``)."""

    target: str
    #: The contract it fills, which names its owner: the plugin that ``offers`` it.
    contract: str
    #: The provider's docstring's first line: what it fills the point with.
    summary: str = ""
    #: The provider's own record each bridge it fills takes, by method (``to_repo`` its ``T``
    #: when not the owner's model, a record bridge the record its fill names), which a
    #: ``Stdin(via=)`` of that bridge reads.
    takes: dict[str, str] = {}
    #: The provider's own record (its ``T``) when it isn't the owner's model, which the
    #: point's page shows (a step kind's fields); ``None``: it keeps the owner's.
    record: str | None = None


class UseDecl(_Frozen):
    """A deprecated name a plugin uses: a contract method it fills, read when it composed, or a
    name its code looked up or called while a command ran."""

    #: The name's surface identity: ``sdk untaped.sdk.human_size``,
    #: ``contract acme.item_source.items``.
    id: str
    how: Literal["fills", "uses"]
    #: The distribution whose major removes it.
    distribution: str
    #: Core's own name: its removal is a bare major (``14.0``).
    core: bool = False
    removed_in: int | None = None
    #: What to use instead, as the deprecation names it.
    replacement: str | None = None
    #: Where the plugin uses it: the provider method's target, or the command that used it
    #: (``untaped acme report``).
    where: str = ""


class PluginDecl(_Frozen):
    """One composed plugin."""

    name: str
    target: str
    #: The top-level package of the entry point's module: every class under it is the plugin's.
    package: str
    summary: str
    doc: str
    settings: str
    stability: StabilityDecl | None = None
    commands: tuple[CommandDecl | GroupDecl, ...] = ()
    #: The command ``untaped <plugin>`` runs on its own (``runs = Check``).
    runs: CommandDecl | None = None
    offers: tuple[str, ...] = ()
    #: The extension points ``offers`` makes, in its order.
    points: tuple[PointDecl, ...] = ()
    fills: tuple[FillDecl, ...] = ()
    #: The guides its commands link "Read first", wherever their classes live.
    guides: tuple[GuideDecl, ...] = ()
    skill: str | None = None
    blocks: tuple[BlockDecl, ...] = ()
    #: Its commands mount at the root (core's): ``untaped plugin``, not ``untaped untaped plugin``.
    root: bool = False
    #: The deprecated contract methods it fills, read when it composed.
    uses: tuple[UseDecl, ...] = ()
    #: Released and tested with what it uses (untaped's own, or every requirement pinned to its
    #: version): neither its fills nor what it uses while a command runs are recorded.
    lockstep: bool = False

    def command_words(self) -> set[str]:
        """The first word of each of its commands, deprecated aliases included."""
        found: set[str] = set()
        for node in self.commands:
            found.add(node.name)
            if isinstance(node, CommandDecl):
                found.update(alias.name for alias in node.aliases)
        return found


class Problem(_Frozen):
    """Why composition refused a plugin: a rule and what breaks it, naming the class or field."""

    rule: str
    where: str
    detail: str

    def __str__(self) -> str:
        return f"{self.where}: {self.detail} [{self.rule}]"


class Quarantined(_Frozen):
    """A plugin composition refused, with every problem it found.

    ``reason`` is the quarantine reason core reports: every problem of the
    walk is ``bad-plugin-class``; a check after the walk (its settings' key
    declarations, say) gives its own, with its one problem. ``fix`` is what to
    do about it, when the check says.
    """

    name: str
    target: str
    problems: tuple[Problem, ...]
    reason: str = "bad-plugin-class"
    fix: str = ""

    @property
    def detail(self) -> str:
        """What the quarantine record says: every problem, or the check's own words."""
        if self.reason == "bad-plugin-class":
            return "; ".join(map(str, self.problems))
        return "; ".join(problem.detail for problem in self.problems)


class Declaration(_Frozen):
    """Every composed plugin, every kind, and the plugins refused."""

    plugins: tuple[PluginDecl, ...] = ()
    kinds: tuple[KindDecl, ...] = ()
    quarantined: tuple[Quarantined, ...] = ()

    def plugin(self, name: str) -> PluginDecl:
        """The composed plugin ``name``; ``LookupError`` when there is none."""
        for plugin in self.plugins:
            if plugin.name == name:
                return plugin
        raise LookupError(f"no composed plugin named {name!r}")

    def owner_of(self, module: str) -> str | None:
        """The plugin owning the classes defined in ``module`` (by its entry point's package)."""
        top = module.partition(".")[0]
        return next((plugin.name for plugin in self.plugins if plugin.package == top), None)

    def commands(self) -> list[CommandDecl]:
        """Every command, depth first, the plugins' roots included."""
        found: list[CommandDecl] = []

        def walk(nodes: tuple[CommandDecl | GroupDecl, ...]) -> None:
            for node in nodes:
                if isinstance(node, GroupDecl):
                    if node.runs is not None:
                        found.append(node.runs)
                    walk(node.commands)
                else:
                    found.append(node)

        for plugin in self.plugins:
            if plugin.runs is not None:
                found.append(plugin.runs)
            walk(plugin.commands)
        return found

    def words(self, command: CommandDecl) -> tuple[str, ...]:
        """The words ``command`` is typed as after ``untaped``: a root plugin's without its name."""
        root = any(plugin.root and plugin.name == command.path[0] for plugin in self.plugins)
        return command.path[1:] if root else command.path

    def usage(self, command: CommandDecl) -> str:
        """The usage line ``--help`` and the command's page show: its words, arguments, options.

        An argument is named as its field is (``[CMD]`` when optional, ``PATHS...``
        for a list), a required flag with its value, then ``[OPTIONS]`` when an
        optional flag is left; a deprecated option is not listed, as in ``--help``.
        """
        words = ["untaped", *self.words(command)]
        listed = [option for option in command.options if option.shown]
        for option in listed:
            if option.positional:
                name = option.argument
                words.append(name if option.required else f"[{name}]")
            elif option.required:
                words.append(f"{option.flag} {option.metavar}")
        if any(not option.positional and not option.required for option in listed):
            words.append("[OPTIONS]")
        return " ".join(words)

    def section_of(self, settings_target: str) -> str | None:
        """The config section of the plugin whose settings model is ``settings_target``."""
        return next((p.name for p in self.plugins if p.settings == settings_target), None)

    def spell(self, spelled: SpelledCommand) -> str:
        """The command line a :class:`~untaped.sdk.plugin.SpelledCommand` stands for.

        A ``key(...)`` argument is spelled as its full dotted setting key.
        """
        return self._line(target_of(spelled.command), spelled.args)

    def remove_line(self, plugin: str, rows: str, key: str) -> str | None:
        """The command line removing row ``key`` of ``plugin``'s state rows ``rows``.

        ``None`` when no command of the plugin marks itself ``removes =`` them;
        :class:`LookupError` when the plugin or the rows were not composed.
        """
        block = next(
            (b for b in self.plugin(plugin).blocks if b.block == "state-rows" and b.name == rows),
            None,
        )
        if block is None:
            raise LookupError(f"{plugin} holds no state rows named {rows!r}")
        if block.removed_by is None:
            return None
        flag = () if block.removed_with is None else (block.removed_with,)
        return self._line(block.removed_by, (*flag, shlex.quote(key)))

    def _line(self, target: str, args: tuple[object, ...]) -> str:
        from untaped.sdk._keys import SettingKey  # noqa: PLC0415 - only a spelled hint needs it

        command = next((c for c in self.commands() if c.target == target), None)
        if command is None:
            raise LookupError(f"{target} is not a composed command")
        words = ["untaped", *self.words(command)]
        for arg in args:
            if isinstance(arg, SettingKey):
                section = self.section_of(target_of(SettingKey.model_of(arg)))
                words.append(".".join(p for p in (section, str(arg)) if p))
            else:
                words.append(str(arg))
        return " ".join(words)


class KeptDeclaration(_Frozen):
    """Core's kept composition: the declaration, and the candidates it was composed from.

    ``candidates`` is a digest of every candidate field composition reads
    (group, ``Requires-Dist``, version...), so a kept declaration whose
    candidates changed under the same cache key is composed again.
    """

    candidates: str
    declaration: Declaration


GroupDecl.model_rebuild()
FieldDecl.model_rebuild()


def target_of(obj: object) -> str:
    """``module:Qualname`` of a class or function: how the declaration names code."""
    return f"{getattr(obj, '__module__', '?')}:{getattr(obj, '__qualname__', repr(obj))}"
