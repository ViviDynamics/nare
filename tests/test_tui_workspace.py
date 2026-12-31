"""Keyboard journeys in the interactive app and resume list."""

from pathlib import Path

from textual import events
from textual.widgets import Input, OptionList, TextArea

from fake_provider import FakeProvider, text_reply
from nare.session import SavedSession
from nare.tui.app import SessionPicker, Transcript
from test_tui_app import Gated, make, submit, text_of, until


async def test_recall_restores_unsent_draft(tmp_path: Path) -> None:
    provider = FakeProvider([text_reply("one"), text_reply("two")])
    app = make(tmp_path, provider)
    async with app.run_test() as pilot:
        for text in ("first", "second"):
            await submit(pilot, app, text)
            await until(pilot, lambda: app.run_state == "done")
        field = app.query_one("#input", Input)
        field.value = "draft"
        for key, expected in [
            ("up", "second"),
            ("up", "first"),
            ("up", "first"),
            ("down", "second"),
            ("down", "draft"),
        ]:
            await pilot.press(key)
            assert field.value == expected
            assert field.cursor_position == len(expected)
        assert len(provider.calls) == 2


async def test_multiline_paste_waits_for_explicit_send(tmp_path: Path) -> None:
    provider = FakeProvider([text_reply("sent")])
    app = make(tmp_path, provider)
    async with app.run_test() as pilot:
        field = app.query_one("#input", Input)
        field.value = "prefix "
        field.cursor_position = 7
        field.post_message(events.Paste("a\nb"))
        await until(pilot, lambda: isinstance(app.focused, TextArea))
        assert app.screen.query_one(TextArea).text == "prefix a\nb"
        await pilot.press("escape")
        assert field.value == "prefix " and not provider.calls
        await pilot.press("ctrl+g", "a", "enter", "b")
        assert not provider.calls
        await pilot.press("ctrl+s")
        await until(pilot, lambda: app.run_state == "done")
        assert provider.calls[0][0][0].content[0]["text"] == "prefix a\nb"
        assert app.focused is field and not field.value


async def test_session_help_and_resize_keep_prompt_available(tmp_path: Path) -> None:
    app = make(tmp_path, FakeProvider([]))
    async with app.run_test(size=(110, 30)) as pilot:
        field = app.query_one("#input", Input)
        assert "fake" in text_of(app, "#workspace")
        field.value = "unsent"
        await pilot.press("f1")
        detail = str(app.screen.query_one("#session-detail").render())
        assert str(tmp_path / "s.json") in detail
        await pilot.press("escape")
        assert field.value == "unsent" and app.focused is field
        await pilot.resize_terminal(42, 12)
        await pilot.pause()
        assert "fake" in text_of(app, "#workspace")
        assert field.region.bottom <= 11
        assert app.query_one(Transcript).size.height > 2
        assert "ready" in text_of(app, "#status").lower()


async def test_search_recomputes_the_chosen_session(tmp_path: Path) -> None:
    rows = [
        SavedSession(tmp_path / name, name, 0.0, "done", 1)
        for name in ["one", "[b]eta", "beta docs"]
    ]
    picker = SessionPicker(rows)
    async with picker.run_test() as pilot:
        await pilot.press("z", "enter")
        assert picker.query_one(OptionList).option_count == 0
        await pilot.press("backspace", "E", "T", "A")
        assert picker.query_one(OptionList).option_count == 2
        await pilot.press("down", "enter")
    assert picker.return_value == str(rows[-1].path)


async def test_editing_a_follow_up_while_the_previous_turn_finishes(
    tmp_path: Path,
) -> None:
    provider = Gated()
    app = make(tmp_path, provider, prompt="first")
    async with app.run_test() as pilot:
        await until(pilot, lambda: provider.calls == 1)
        await pilot.press("ctrl+g", "a", "enter", "b")
        provider.release.set()
        await until(pilot, lambda: app.run_state == "done")
        editor = app.screen.query_one(TextArea)
        assert app.focused is editor and editor.text == "a\nb"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: provider.calls == 2)
        assert provider.seen[1][-1].content[-1]["text"] == "a\nb"


async def test_auto_follow_up_keeps_a_new_unsent_draft(tmp_path: Path) -> None:
    provider = Gated()
    app = make(tmp_path, provider, prompt="first")
    async with app.run_test() as pilot:
        await until(pilot, lambda: provider.calls == 1)
        await submit(pilot, app, "next")
        field = app.query_one(Input)
        field.value = "draft"
        provider.release.set()
        await until(pilot, lambda: provider.calls == 2)
        assert field.value == "draft"


async def test_starters_are_editable_and_do_not_send_or_replace_a_draft(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([])
    app = make(tmp_path, provider)
    app.warning = None
    async with app.run_test(size=(66, 18)) as pilot:
        field = app.query_one(Input)
        assert app.query_one("#intro").region.height >= 5
        await pilot.press("f2")
        assert field.value.startswith("Review")
        review = field.value
        await pilot.press("f3")
        assert field.value == review
        field.value = ""
        await pilot.press("f3")
        assert field.value.startswith("Explain")
        assert not provider.calls
