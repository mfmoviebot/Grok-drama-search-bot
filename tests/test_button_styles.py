import asyncio
from types import SimpleNamespace

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from helpers import button_styles


def test_buttons_receive_requested_color_categories_and_keep_actions():
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("Back", callback_data="back"), InlineKeyboardButton("Cancel", callback_data="cancel")],
        [InlineKeyboardButton("Remove channel", callback_data="remove"), InlineKeyboardButton("Save", callback_data="save")],
        [InlineKeyboardButton("OK", callback_data="ok"), InlineKeyboardButton("Join main channel", url="https://t.me/main")],
        [InlineKeyboardButton("Select quality", callback_data="quality")],
    ])

    result = button_styles.styled_reply_markup(markup)
    buttons = [button for row in result["inline_keyboard"] for button in row]

    assert [button["style"] for button in buttons] == [
        "danger", "danger", "danger", "success", "success", "primary", "primary",
    ]
    assert buttons[0]["callback_data"] == "back"
    assert buttons[5]["url"] == "https://t.me/main"


def test_client_send_and_edit_methods_apply_styles_after_message_write(monkeypatch):
    applied = []

    async def record_apply(token, chat_id, message_id, markup):
        applied.append((token, chat_id, message_id, markup))
        return True

    monkeypatch.setattr(button_styles, "apply_button_styles", record_apply)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Save", callback_data="save")]])

    class Client:
        async def send_message(self, chat_id, _text, **_kwargs):
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=101)

        async def edit_message_text(self, chat_id, message_id, _text, **_kwargs):
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=message_id)

        async def edit_message_reply_markup(self, chat_id, message_id, **_kwargs):
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=message_id)

    client = Client()
    button_styles.install_button_styles(client, "test-token")

    async def exercise():
        await client.send_message(123, "hello", reply_markup=markup)
        await client.edit_message_text(123, 101, "updated", reply_markup=markup)
        await client.edit_message_reply_markup(123, 101, reply_markup=markup)

    asyncio.run(exercise())

    assert [(token, chat_id, message_id) for token, chat_id, message_id, _ in applied] == [
        ("test-token", 123, 101),
        ("test-token", 123, 101),
        ("test-token", 123, 101),
    ]
