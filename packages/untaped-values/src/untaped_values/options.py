"""The ``Vars`` option block: ``--var``, ``--vars-file`` and ``--non-interactive``.

A command that takes input values declares ``vars: Vars``; its docstring is
the one guide every such command links.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from untaped.sdk import ExistingFile, KeyValue, experimental


@experimental
class Vars(BaseModel):
    """Where an input's value comes from, how values are parsed, and when it prompts.

    Read before passing values to a command that takes them.

    ## Where a value comes from

    A file declares its inputs, each with a `type` and maybe a `default`. For
    each input, the first of these that gives a value wins:

    1. `--var NAME=VALUE`, then the `--vars-file` files (a later file wins
       over an earlier one);
    2. any source the command's own guide adds;
    3. the input's `default`;
    4. a prompt at a terminal, for an input that must have a value.

    A name the file doesn't declare is refused as a usage error (exit 2), and
    the message lists the declared ones.

    ## How values are parsed

    - `--var` gives text. A `bool` takes `1/true/yes/on` or `0/false/no/off`.
      A `list` takes a YAML list (`--var 'cols=[name, owner]'`) or
      comma-separated text (`--var cols=name,owner`); a `dict` takes a YAML
      mapping (`--var 'labels={team: core}'`).
    - A `list`'s elements and a `dict`'s values stay as given (YAML numbers
      and mappings included, text from comma-separated text) unless the file
      types them.
    - `--vars-file` values are YAML: a text input keeps a number's spelling
      (`3.10`, `0755`), any other input reads it as YAML does (`3.10` is
      `3.1`). A value YAML reads as true or false (`yes`, `on`) reaches a
      text input as `True` or `False`, with a warning: quote it.

    ## Secrets and placeholders

    An input declared `secret: true` is asked hidden and shown as `***` in
    rows and messages. Text fields render `{{ name }}` placeholders from the
    values; a secret, `list` or `dict` input can't be placed in a field such
    as a path or a command line.

    ## Prompts

    Only an input that must have a value and has none prompts, and only when
    stdin is a terminal. A `choice` is picked from its list, a `bool` is a
    yes or no question, and a `list` is answered as comma-separated text. An
    answer that doesn't convert to the input's type gets a warning and the
    same question again. A `dict` never prompts: when one is missing, nothing
    prompts. With no terminal, with `--non-interactive` or with a missing
    `dict`, the command names every missing input at once.
    """

    var: list[KeyValue] = Field(
        default_factory=list,
        description="Input value as NAME=VALUE (repeatable; wins over --vars-file).",
    )
    vars_file: list[ExistingFile] = Field(
        default_factory=list,
        description="YAML mapping of input values (repeatable; later files win).",
    )
    non_interactive: bool = Field(
        False, description="Fail on missing required values instead of prompting at a terminal."
    )

    def values(self) -> dict[str, object]:
        """The ``--vars-file`` mappings in order, then the ``--var`` pairs over them."""
        from untaped_values._spelling import read_spelled  # noqa: PLC0415 - only when read

        merged: dict[str, object] = {}
        for path in self.vars_file:
            merged.update(read_spelled(path, flag="--vars-file"))
        merged.update(dict(self.var))
        return merged
