# Screens

A screen is an interactive terminal UI built on untaped's screen runtime
(`untaped.screen`, outside the SDK): a full screen (or one inline question)
with a footer of keys, drawn in the user's theme. untaped owns the shared
behavior (keys, look, the refusal when there is no terminal, testing), so a
screen declares what it shows and does and nothing else. Screens are
[experimental](./versioning.md#experimental): the API may change in a minor
release. A plugin imports the kit from `untaped.screen.core` and the modules
of `untaped.screen.components`, and never imports `prompt_toolkit`;
`untaped lint` flags it (see [Enforcement](./reference/conventions.md#enforcement)).

## A screen

A screen is three pure functions plus declarations. The model is a frozen
dataclass; `update` returns the next model and the commands to run; `view`
returns a Rich renderable. In a command, `self.ctx.terminal.run(screen)`
returns what the screen quits with:

```python
from dataclasses import dataclass, replace

from rich.text import Text
from untaped.screen.core import Cmd, Frame, KeyPress, Quit, Screen


@dataclass(frozen=True)
class Model:
    name: str = ""


def update(model: Model, message: object) -> tuple[Model, list[Cmd]]:
    match message:
        case KeyPress("enter"):
            return model, [Cmd.send(Quit(model.name))]
        case KeyPress(name) if len(name) == 1:
            return replace(model, name=model.name + name), []
    return model, []


def view(model: Model, frame: Frame) -> Text:
    return Text(f"name: {model.name}", style=frame.style("screen.value"))


SCREEN = Screen(
    init=lambda: (Model(), []),
    update=update,
    view=view,
    title="Name it",
    command="untaped acme name",
    alternative="untaped acme name --name NAME",
)

name = self.ctx.terminal.run(SCREEN)  # in the command's run
```

`init` returns the first model and the commands to start with (`[]` for
none); it runs once, when the screen opens. `title` names the screen: the
runtime does not draw it (draw your own heading in `view`), but it labels the
screen where a test backend records or reports one. `command` and
`alternative` are what the user sees when there is no terminal (see
[Without a terminal](#without-a-terminal)).

`terminal.run` raises `OperationCancelledError` when the user backs out, and
`PromptInterruptedError` (exit 130) on an interrupt, as every prompt does. A
screen returns a value only by sending `Quit(result)`; `Cancel()` or an
unhandled esc ends it without one, and an unhandled ctrl-c ends it as an
interrupt. `layout` is `"full"` (the default: the alternate screen, the whole
terminal) or `"inline"` (below the cursor, erased when done); use inline only
for a single question. An inline screen leaves nothing behind; the built-in
prompts (`terminal.text`, `terminal.confirm`, ...) print the answer as one plain
`question: answer` line after they close, and a screen that wants a record does
the same.

## Messages and keys

`update` receives `KeyPress(name)` (a character of text is its own name, a space
is `" "`; any other key is one of `up`, `down`, `left`, `right`, `home`, `end`,
`pageup`, `pagedown`, `tab`, `shift-tab`, `enter`, `esc`, `backspace`,
`delete`, `ctrl-left`, `ctrl-right`, `ctrl-delete`, `ctrl-a`, `ctrl-e`,
`ctrl-k`, `ctrl-u`, `ctrl-w`, `ctrl-s`, `ctrl-c`, `ctrl-d` or `ctrl-r`, the
names a `Binding` and `drive_screen` also accept),
`Paste(text)`, `Resize(width, height)`, a command's message and
`CmdError(error)` when a command raised. An escape is `esc` only when it
arrives alone. Alt with a key sends an escape and the key together, so the
chords a text line knows arrive as the key that does the same: alt-b and
alt-left as `ctrl-left`, alt-f and alt-right as `ctrl-right`, alt-backspace as
`ctrl-w`, alt-d and alt-delete as `ctrl-delete`. Any other escape sequence (a
chord nothing knows, a key or a report the terminal library cannot name) is
dropped whole. The shared keys are the SDK's, and a screen cannot rebind them:

| Key | Message sent | When still unhandled |
|---|---|---|
| esc | `Back` | cancels |
| ctrl-c | `Interrupt` | cancels as an interrupt |
| tab, shift-tab | `NextField`, `PrevField` | ignored |
| enter | `Activate` | ignored |
| ctrl-s | `Submit` | ignored |
| ? | `Help` (news only) | opens the help overlay |

A key goes to `update` first (where the focused component lives), then to the
screen's own `keys` (`Binding(key, label, message)`, active while its `when`
holds), then to the shared keys. So `?` typed in a text field is text, and it
opens help only when nothing took it. "Handled" means `update` returned a
different model object or any command, so return the same model for a key you
ignore. The footer and the help overlay are built from the bindings; a binding
with `message=None` only documents a key a component handles.

A screen cannot rebind a shared key, but it can say what the key does there:
`Screen(shared_labels={"ctrl-s": "create", "tab": "pane"})` relabels it in the
help overlay and adds it to the footer (the overlay otherwise says "submit" and
"next field", and the footer lists only the bindings, `esc` and `?`). A value
may be a function of the model returning the label, or `None` for the default
label and no footer entry, so `enter` can read "edit" only where it edits. It
changes only what is written, never what the key does. `? help` is the one
shared key the footer lists unasked: give `"?"` the label `None` (from a
function of the model, where it depends on the focus) wherever the focused
component takes a `?` as text, so the footer never offers a help the key
would not open. When the footer is too
narrow, entries are dropped from the last to the first (they stay in the
overlay), but never the ones that commit or leave: a labelled `ctrl-s` or
`ctrl-c`, `esc` and `? help`. So label `ctrl-s` wherever it is the only way to
keep what the screen holds. In a terminal too short for every key, the overlay
keeps its box and scrolls: up, down, pageup, pagedown, home and end move it,
and its first or last row names the key that reaches the keys hidden on that
side and how many they are (`down  … 6 more`).

## Commands

A `Cmd` is a function that returns a message (or `None`). It runs off the event
loop and its message comes back to `update`:

- `Cmd(fn)` runs in the background; quitting abandons it.
- `Cmd(fn, write=True)` runs to completion even if the user quits: the footer
  reads "saving" until it finishes. One write runs at a time, in order. Use it
  for anything that must not be left half done.
- `Cmd(fn, suspend=True)` leaves the screen and gives `fn` the real terminal,
  for a password prompt or a pinentry, then redraws. A ctrl-c typed there
  reaches the screen as the `ctrl-c` key, so it ends as it does anywhere else.
- `Cmd.send(message)` delivers a message in the same turn, with no thread.

Every command runs in the context captured when it was issued, so the run it
was issued in and the context variables the caller set are visible in it. A
command that raises arrives as `CmdError`, never as a crash.

## Without a terminal

`terminal.run` (and `terminal.pick_many`, which is a screen too, and the one-shot prompts, once
stdin is a terminal) uses stdin and stderr when
both are terminals. Otherwise (piped stdin, a redirected stderr) it draws on the
controlling terminal, so a screen never paints into a file. Only when none can
be opened does it fail with a usage error that names the screen's `command` and
its required `alternative`, the non-interactive way to do the same thing.
`Screen` refuses an empty one, so every screen has one. A prompt backend that
sets `needs_terminal = False` (the scripted one does) gets the screen without
any terminal being looked for.

## Drawing

A view returns a Rich renderable, and a plain `str` is literal text: markup,
emoji and highlighting are off, so a title such as `[WIP] fix [/]` prints as
is. Take every glyph, color and border from the `Frame` the view receives
(`frame.symbol(name)`, `frame.style(role)`, `frame.box()`), never a literal, so
a theme change reaches every screen. The names are declared; the
[settings reference](./reference/config.md) lists `untaped.ui.symbols` and
`untaped.ui.color_roles`. Tables and detail views do not read the `screen.*` roles.

Every glyph and colour a component draws is a token, the caret and bold
emphasis too: `screen.caret` (reverse by default) styles the caret and the
character under it, and `screen.emphasis` (bold by default) the chosen value,
the on/off symbols and the primary button's label, and `screen.match` (bold and
underlined by default) the letters a search matched, so a theme can restyle them.
Two things stay structural text and are not tokens: the `[` and `]` around a
`MultiList` mark, and the terminal's `dim` attribute, which a dimmed item layers
over the muted colour.

One color decision (`NO_COLOR`, `COLORTERM`, `TERM`) reaches both Rich and the
terminal library. Under `NO_COLOR` the cursor row keeps only bold, so a screen
must not rely on color alone.

## Components

Ready-made components are frozen dataclasses with one shape. The constructor
is the component's `init`, `update(message)` returns the component and its
commands, and `view(frame, focused=..., width=...)` draws it; the parent (the
screen, a `Tabs`) owns focus and passes it in. A screen keeps components in its
model and delegates: `field, cmds = model.name.update(message)`. Each has
`value`, `error`, `with_error(text)` and `validate()`, which returns the error
text (empty when fine) and never sets it. `Field` is that contract as a type.

A component returns the same object for a message it does not consume, so the
keys above reach the screen only when it passed: a `?` typed in a `TextInput`
is text, tab accepts a completion before it moves focus, esc closes an open
`Select` before it goes back, and enter opens one before it submits.

The text components edit one way: left, right, home and end move the caret
(`ctrl-a` and `ctrl-e` are home and end too), `ctrl-left` and `ctrl-right`
move it a word at a time, backspace and delete remove a character, `ctrl-w`
and `ctrl-delete` the word before or after the caret, `ctrl-k` what follows
the caret, and `ctrl-u` clears the line. A paste lands at the caret as one line:
each run of line breaks and tabs becomes one space, so pasted words stay
apart (a `Paste` keeps its line breaks, as `\n`, and its tabs for a component
that wants them, such as a list editor that makes an item of each line).
Typed or pasted, every character is kept but a control character
(`untaped.screen.core.is_text`): a zero-width joiner or non-joiner and a
no-break space are part of the text.

| Component | Holds |
|---|---|
| `TextInput` | a line of text, with an optional list of completions that opens once the user edits (a starting value is never rewritten by tab) |
| `PathInput` | a `TextInput` that completes filesystem paths (the first 500 entries of the directory) |
| `SecretInput` | a `SecretStr`, masked; the secret never reaches a frame or a `repr` |
| `NumberInput` | a number with optional bounds; `value` is the parsed number |
| `Check` | a boolean, shown as the `on` or `off` symbol alone; space toggles it, enter is left to the screen |
| `Select` | one choice, closed until enter opens it |
| `SingleList`, `MultiList` | one or many choices, all showing, as `ListItem` rows |
| `Cycle` | a value changed with left and right, or inherited |
| `Tabs`, `Tab` | tabs that each show their own fields; `value` is the active tab's |
| `Buttons`, `Button` | actions; activating one sends `Pressed(id)`. A primary button always has the bright ring and a bold label, a secondary one the muted border, a ghost one is plain text; focus is the cursor highlight on the focused button's label row |
| `SearchList` | a search box over a long list: typing filters (fuzzy, matched letters bold and underlined), enter toggles or picks |
| `Tree`, `TreeRow` | rows that expand into children; right and left open, close and step out |
| `Tags` | the chosen items as removable badges, with a `SearchList` menu to add more |
| `Form` | named fields in focus order with per-field validation; `Submit` sends `Submitted(values)` |
| `Panes` | two components in bordered panes (side by side from 100 columns, stacked below), focus moving between them |
| `Viewport` | a scrolling window over long content: which rows show, scrolling by key, following a cursor |

A `Form` hands tab and shift-tab to its parent at either end, so a `Panes` (or
your screen) takes the move after the last field; a field that consumes a key
keeps it. `Submit` (ctrl-s), or enter on a field that has no use for it, validates
every field, shows each error, focuses the first bad one and sends
`Submitted(values)` when all pass; enter on a `Buttons` row presses the button
instead. Lists (`SearchList`, `Tree`, `Tags`, and the choice lists) build only
the rows in view, so a thousand items cost no more than ten; `Viewport` does
that arithmetic (which rows show, scrolling, following a cursor) for your own
views. A list longer than its window says so: the first or last line of the
window reads `… N more` for the rows hidden on that side (`window_lines` in
`untaped.screen.components.draw` draws a window this way for your own rows; a
`SearchList` has its count line instead), and a `Form` taller than its
frame says the same for the fields above and below. Up and down move a row, home and
end go to the first and last, and pageup and pagedown move a page: the window
less those two lines. A row too narrow for its label and its right-hand detail (a
`ListItem.detail`, a `TreeRow.summary`) cuts the detail, then leaves it out,
before it cuts the label.

`terminal.pick_many`, the workspace picker, is a screen built from `Panes`,
`SearchList`, `Tree`, `TextInput` and `Buttons`; its `PickRequest` names the
`command` and `alternative` the no-terminal refusal shows (generic ones when it
leaves them unset). `allow_empty` lets it confirm with nothing selected; a
request that has a title still requires one. It ends as `terminal.run` does:
esc cancels and ctrl-c is an interrupt (exit 130), each after asking when a
selection would be lost.

`untaped setup` is built from the same components; each setting's field is
picked from the shape of its type (a `Check` for a `bool`, a `NumberInput` for
a number, a `SingleList` or `Select` for a `Literal`, a list editor for a
`list[str]`, a row per name for a map that declares its names, such as
`untaped.ui.symbols`, a row per ranking for a contract owner's `extensions`), never
from its key, so a plugin's settings need no screen code: the help under a setting's row is its
`Field(description=...)` and its bounds (`gt=0` reads "Above 0."). A command
that builds its screen only after reading config or probing a store asks
`terminal.require_screen_terminal(command=..., alternative=...)` first, so a run
without a terminal exits 2 having touched nothing. A command whose screen
replaces its rows opens it only as a pager would: when `output.to_terminal`
(stdout is a terminal), no format is named (`output.format_chosen` is false),
no `--columns` is given (`output.requested is None`) and stdin can prompt;
otherwise it prints the rows.

A `Panes` side may also be a drawing (a function `(frame, focused) ->
renderable`) for a pane whose model the screen owns; `SearchList` and `Tree`
take `window_rows` to fit a smaller pane, and `Buttons.boxed_width` says how
wide a boxed row is.

The one-shot prompts (`terminal.text`, `terminal.secret`, `terminal.select`,
`terminal.confirm`) are inline screens built from `TextInput`, `SecretInput`,
`SingleList` and `SearchList`, so they look and key like every
other screen. Esc cancels one (its footer says `esc cancel`, `esc clear` while a
search query is typed), and so does ctrl-d on an empty answer, as on a line
prompt; at the `Confirm` block's question either is a no (`cancelled; no
changes made`, exit 1). A prompt that takes text types a `?`, so only the list prompt offers
`? help`. In `terminal.select` the mark stays on the default, the current value:
enter answers with the highlighted row and the space bar picks nothing. The window of a list is cut to the terminal's height. Unlike `terminal.run`,
a prompt needs a terminal on stdin (a piped stdin is refused with a usage
error, unless `terminal.terminal()` or the `Confirm` block secured one); like it, a prompt
draws on stderr when that is a terminal and on the controlling terminal when it
is redirected, so it never paints into a log.

The look comes from the theme: the label sits in the top border, the caret is
drawn, help is muted below, an error is a red border and message, and the only
fill is the highlighted cursor row. With `untaped.ui.border: none` a field is its label
line, its value and its help line.

## Testing

`untaped.sdk.testing.drive_screen(screen, keys, size=(100, 30))` runs a screen
without a terminal and returns a `ScreenRun`: the plain-text frame after each
key (`frames`), the last (`frame`), the `result`, the `outcome` and the final
`model`. Keys are names, single characters, `Paste(...)` or `Resize(...)`; any
other string raises, so a typo fails loudly. Commands run synchronously after
each key; pass `commands={name: message}` to stub one by its `Cmd.name`.

A command's own test does not run the screen: script the `terminal` fixture's
next screens with a result, a `Quit(result)`, a `Cancel()`, an exception
(instance or class) to raise or `ScreenKeys("a", "enter")` to replay through
the real screen. The scripted terminal never touches a real one, so the
command's `Terminal.run` and `Terminal.pick_many` do not look for one.

```python
from acme.plugin import Acme  # `acme name` runs the "Name it" screen
from untaped.sdk.testing import ScreenKeys, ScriptedTerminal, install


def test_name_it(terminal: ScriptedTerminal) -> None:
    terminal.screens(ScreenKeys("a", "b", "enter"))
    ran = install(Acme).cli("acme name")
    assert ran.exit == 0
    assert terminal.asked == [("run_screen", "Name it")]
```
