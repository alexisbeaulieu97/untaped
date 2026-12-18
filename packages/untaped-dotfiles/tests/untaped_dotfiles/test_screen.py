"""``show``'s screen, driven key by key: what it changes, and that it saves once."""

from __future__ import annotations

from untaped.sdk.testing import drive_screen
from untaped_dotfiles.policy import Policy
from untaped_dotfiles.records import CheckDetail, FileDetail, ItemDetail, PackageDetail, StepDetail
from untaped_dotfiles.screen import Choices, PackageView, ShowResult, show_screen
from untaped_dotfiles.settings import ItemChoice, PackageChoice
from untaped_values.api import Input

AT = ("dotfiles", "git")


def _view(refused: str | None = None) -> PackageView:
    detail = PackageDetail(
        source="dotfiles",
        name="git",
        on=False,
        suggested=Policy.SYNC,
        description="Global gitignore and identity",
        items=(ItemDetail(name="ignore", enabled=True), ItemDetail(name="identity", enabled=True)),
    )
    inputs = {
        "git_email": Input(description="Email on commits"),
        "token": Input(description="A token", secret=True),
        "jobs": Input(description="How many at once", type="int"),
    }
    return PackageView(detail=detail, spelled="git", refused=refused, inputs=inputs)


def _drive(
    keys: list[str],
    choice: PackageChoice | None = None,
    *,
    refused: str | None = None,
    size: tuple[int, int] = (110, 24),
) -> tuple[ShowResult | None, list[Choices], str]:
    saved: list[Choices] = []
    screen = show_screen(
        [_view(refused)],
        {AT: choice},
        save=lambda result: saved.append(result.changes),
        command="untaped dotfiles show",
        alternative="untaped dotfiles show --format json",
    )
    ran = drive_screen(screen, keys, size=size)
    return ran.result, saved, ran.frame


def test_toggle_cycle_and_edit_save_once() -> None:
    keys = ["down", " ", "p", "right", "down", "e", *"a@example.com", "enter", "ctrl-s"]
    result, saved, _ = _drive(keys)
    want = PackageChoice(policy=Policy.SYNC, inputs={"git_email": "a@example.com"})
    assert saved == [{AT: want}]
    assert result is not None and result.changes == {AT: want}
    assert result.lines == ("turned on git (sync)", "set git input git_email")
    assert result.turned_on == (AT,)


def test_esc_asks_before_it_drops_unsaved_changes() -> None:
    result, saved, frame = _drive(["down", " ", "p", "esc"])
    assert result is None and "discard 1 unsaved change? y/n" in frame
    result, saved, _ = _drive(["down", " ", "p", "esc", "y"])
    assert saved == [] and result == ShowResult()
    result, saved, frame = _drive(["down", " ", "p", "esc", "esc"])
    assert result is None and "discard" not in frame  # kept: the screen goes on
    result, saved, _ = _drive(["down", " ", "p", "esc", "ctrl-s"])
    assert saved == [{AT: PackageChoice(policy=Policy.SYNC)}]
    result, _, _ = _drive(["down", "esc"])
    assert result == ShowResult()  # nothing changed: esc closes at once


def test_a_package_with_an_item_off_does_not_read_fully_on() -> None:
    _, _, frame = _drive(["down"], PackageChoice(items={"ignore": ItemChoice(enabled=False)}))
    assert "sync, 1 of 2 items" in frame


def test_the_footer_counts_unsaved_changes() -> None:
    _, _, frame = _drive(["down"])
    assert "ctrl-s save " in frame and "unsaved" not in frame
    _, _, frame = _drive(["down", " ", "p"])
    assert "ctrl-s save 1 change" in frame


def test_an_item_turned_on_in_an_off_package_turns_only_it_on() -> None:
    identity = ["down", "right", *["down"] * 5]  # past the package's three inputs and ignore
    result, saved, _ = _drive([*identity, " ", "ctrl-s"])
    want = PackageChoice(items={"ignore": ItemChoice(enabled=False)})
    assert saved == [{AT: want}]
    assert result is not None and result.lines == (
        "turned on git",
        "turned off git/ignore",
    )


def test_an_item_and_a_package_turned_off() -> None:
    on = PackageChoice(policy=Policy.ONCE)
    ignore = ["down", "right", *["down"] * 4]
    result, saved, _ = _drive([*ignore, " ", "p", "ctrl-s"], on)
    want = PackageChoice(policy=Policy.ONCE, items={"ignore": ItemChoice(enabled=False)})
    assert saved == [{AT: want}]
    assert result is not None and result.lines == ("turned off git/ignore",)
    result, saved, _ = _drive(["down", " ", "ctrl-s"], on)
    assert saved == [{AT: None}]
    assert result is not None and result.lines == ("turned off git",)


def test_a_secret_input_is_not_edited() -> None:
    _, saved, frame = _drive(["down", "right", "down", "down", "e"], PackageChoice())
    assert "token is a secret: it is never kept in config.yml" in frame
    assert saved == []


def test_a_bad_answer_stays_in_the_field_until_it_is_fixed() -> None:
    keys = ["down", "right", "down", "down", "down", "e", *"many", "enter"]
    _, saved, frame = _drive([*keys, "ctrl-s"], PackageChoice())
    assert "input 'jobs'" in frame and saved == []
    fixed = [*keys, *["backspace"] * 4, *"4", "enter", "ctrl-s"]
    result, saved, _ = _drive(fixed, PackageChoice())
    assert saved == [{AT: PackageChoice(inputs={"jobs": 4})}]
    assert result is not None and result.lines == ("set git input jobs",)


def test_a_package_that_does_not_apply_stays_off() -> None:
    result, saved, frame = _drive(["down", " "], refused="macos only")
    assert "git can't be turned on here: macos only" in frame
    assert saved == [] and result is None


def test_nothing_changed_saves_nothing() -> None:
    result, saved, _ = _drive(["down", " ", " ", "ctrl-s"])
    assert saved == [] and result == ShowResult()


def test_an_item_policy_chosen_then_turned_off_is_still_said() -> None:
    off = PackageChoice(items={"ignore": ItemChoice(enabled=False)})
    ignore = ["down", "right", *["down"] * 4]
    result, saved, _ = _drive([*ignore, " ", "p", " ", "ctrl-s"], off)
    assert saved == [
        {AT: PackageChoice(items={"ignore": ItemChoice(enabled=False, policy=Policy.SYNC)})}
    ]
    assert result is not None and result.lines == ("policy of git/ignore: sync",)
    result, _, _ = _drive([*ignore, " ", "p", "p", "p", "p", "ctrl-s"], off)
    assert result is not None and result.lines == ("turned on git/ignore",)


def test_turned_off_is_listed_for_the_command_to_say_what_stays() -> None:
    on = PackageChoice()
    result, _, _ = _drive(["down", "right", *["down"] * 4, " ", "ctrl-s"], on)
    assert result is not None and result.turned_off == ((*AT, "ignore"),)
    result, _, _ = _drive(["down", " ", "ctrl-s"], on)
    assert result is not None and result.turned_off == (AT,)


def test_keys_while_saving_wait_for_the_write() -> None:
    saved: list[ShowResult] = []
    screen = show_screen(
        [_view()],
        {AT: None},
        save=saved.append,
        command="untaped dotfiles show",
        alternative="untaped dotfiles show --format json",
    )
    ran = drive_screen(screen, ["down", " ", "ctrl-s", "esc", "ctrl-c"], commands={"save": None})
    assert ran.result is None and "saving; it closes when done" in ran.frame


def test_a_narrow_terminal_still_shows_the_input_being_edited() -> None:
    keys = ["down", " ", "right", "down", "e", *"abc"]
    _, _, frame = _drive(keys, size=(80, 24))
    assert "abc" in frame
    _, _, frame = _drive(["down", " "], refused="macos only", size=(80, 24))
    assert "can't be turned on here: macos only" in frame


_SAVED = PackageChoice(
    policy=Policy.SYNC,
    inputs={"git_email": "saved@example.com", "jobs": 2},
    items={"ignore": ItemChoice(policy=Policy.ONCE)},
)
_IGNORE = ["right", *["down"] * 4]  # from the package's row, past its three inputs


def test_a_package_turned_back_on_by_an_item_keeps_what_was_saved() -> None:
    result, saved, _ = _drive(["down", " ", *_IGNORE, " ", "ctrl-s"], _SAVED)
    assert saved == [] and result == ShowResult()
    off = _SAVED.model_copy(update={"items": {"ignore": ItemChoice(enabled=False)}})
    result, saved, _ = _drive(["down", " ", *_IGNORE, " ", "ctrl-s"], off)
    assert saved == [{AT: _SAVED.model_copy(update={"items": {}})}]
    assert result is not None and result.lines == ("turned on git/ignore",)


def test_a_package_turned_off_and_on_keeps_what_this_session_changed() -> None:
    edit = ["down", "right", "down", "e", *["backspace"] * 17, *"new@example.com", "enter"]
    want = _SAVED.model_copy(
        update={"policy": Policy.ONCE, "inputs": {"git_email": "new@example.com", "jobs": 2}}
    )
    result, saved, _ = _drive([*edit, "up", "p", " ", " ", "ctrl-s"], _SAVED)
    assert saved == [{AT: want}]
    assert result is not None and result.lines == (
        "policy of git: once",
        "set git input git_email",
    )
    _, saved, _ = _drive([*edit, "up", "p", " ", *["down"] * 4, " ", "ctrl-s"], _SAVED)
    assert saved == [{AT: want}]


def test_a_package_never_on_comes_back_as_it_was_turned_on_here() -> None:
    identity = ["down", "right", *["down"] * 5]
    _, saved, _ = _drive([*identity, " ", *["up"] * 5, " ", " ", "ctrl-s"])
    assert saved == [{AT: PackageChoice(items={"ignore": ItemChoice(enabled=False)})}]


def test_a_short_terminal_shows_the_tree_and_the_input_being_edited() -> None:
    edit = ["down", " ", "right", "down", "e", *"abc"]
    for size in ((80, 12), (40, 10), (110, 9)):
        _, _, frame = _drive(edit, size=size)
        lines = frame.split("\n")
        assert len(lines) <= size[1], size
        assert any("abc" in line and "git_email =" not in line for line in lines), (size, frame)
        assert "git_email = (no value)" in frame, size  # the row being answered still shows
        assert "esc cancel edit" in lines[-1], size
        if size[0] >= 80:  # a narrower footer keeps the keys that save or leave
            assert "enter keep" in lines[-1], size
    _, _, roomy = _drive(edit, size=(80, 24))
    assert "Global gitignore and identity" in roomy  # with the rows for it, both panes show


def test_a_short_terminal_still_shows_the_note() -> None:
    secret = ["down", "right", "down", "down", "e"]
    for size in ((80, 12), (40, 10), (110, 6)):
        _, _, frame = _drive(secret, PackageChoice(), size=size)
        assert "token is a secret" in frame, (size, frame)
        assert "config.yml" in frame, size  # the whole note, wrapped where the terminal is narrow
        assert len(frame.split("\n")) <= size[1], size


def test_the_pane_shows_how_a_file_is_placed_and_what_a_step_does() -> None:
    """A link under ``manual`` is placed as a copy; a step with a fix says what it is."""
    ignore = FileDetail(path="git/ignore", target="~/.config/git/ignore", mode="link")
    fisher = StepDetail(
        name="fisher",
        policy=Policy.MANUAL,
        check=CheckDetail(program="fisher"),
        fix="install fisher from https://example.com/fisher",
    )
    email = StepDetail(
        name="user-email",
        policy=Policy.MANUAL,
        check=CheckDetail(command=("git", "config", "user.email"), prints="{{ git_email }}"),
        run=("git", "config", "user.email", "{{ git_email }}"),
    )
    detail = _view().detail.model_copy(
        update={
            "items": (
                ItemDetail(name="ignore", enabled=True, files=(ignore,)),
                ItemDetail(name="identity", enabled=True, steps=(fisher, email)),
            )
        }
    )
    view = PackageView(detail=detail, spelled="git", inputs=_view().inputs)
    choice = PackageChoice(policy=Policy.MANUAL, inputs={"git_email": "a@example.com"})
    screen = show_screen(
        [view],
        {AT: choice},
        save=lambda result: None,
        command="untaped dotfiles show",
        alternative="untaped dotfiles show --format json",
    )
    frame = drive_screen(screen, ["down"], size=(160, 30)).frame
    assert "copy  ~/.config/git/ignore" in frame
    assert "fisher: report only, if `fisher` is not on PATH: install fisher" in frame
    assert "None" not in frame
    assert "user.email a@example.com" in frame  # the answer, not its placeholder
    sync = drive_screen(screen, ["down", "p", "p"], size=(160, 30)).frame  # author's, then sync
    assert "link  ~/.config/git/ignore" in sync
