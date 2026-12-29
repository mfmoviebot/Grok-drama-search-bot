"""Apply Telegram Bot API button colors to Pyrogram-generated inline keyboards.

Pyrogram 2.x predates Telegram's Bot API ``style`` field. Messages and callback
handling remain on Pyrogram/MTProto; after sending or editing a keyboard, this
module updates only its reply markup via the official Bot API.
"""
import logging
import re

import aiohttp

log = logging.getLogger(__name__)

_DANGER = re.compile(r"\b(back|cancel|remove|delete|reject|clear|close|stop|disable|off)\b", re.I)
_SUCCESS = re.compile(r"\b(save|ok|okay|yes|confirm|approve|add|update|activate|submit|enable)\b", re.I)


def button_style(text):
    """Choose red for destructive/navigation, green for confirmation, blue otherwise."""
    label = str(text or "").strip()
    if _DANGER.search(label):
        return "danger"
    if _SUCCESS.search(label):
        return "success"
    return "primary"


def styled_reply_markup(markup):
    """Convert a Pyrogram inline keyboard into Bot API JSON and add button styles."""
    rows = getattr(markup, "inline_keyboard", None)
    if rows is None:
        return None
    inline_keyboard = []
    for row in rows:
        styled_row = []
        for button in row:
            item = {"text": str(button.text), "style": button_style(button.text)}
            callback_data = getattr(button, "callback_data", None)
            url = getattr(button, "url", None)
            if callback_data is not None:
                item["callback_data"] = callback_data.decode("utf-8") if isinstance(callback_data, bytes) else str(callback_data)
            elif url is not None:
                item["url"] = url
            elif getattr(button, "web_app", None) is not None:
                item["web_app"] = {"url": button.web_app.url}
            elif getattr(button, "login_url", None) is not None:
                item["login_url"] = {"url": button.login_url.url}
            elif getattr(button, "switch_inline_query", None) is not None:
                item["switch_inline_query"] = button.switch_inline_query
            elif getattr(button, "switch_inline_query_current_chat", None) is not None:
                item["switch_inline_query_current_chat"] = button.switch_inline_query_current_chat
            elif getattr(button, "user_id", None) is not None:
                item["url"] = f"tg://user?id={button.user_id}"
            elif getattr(button, "callback_game", None) is not None:
                item["callback_game"] = {}
            else:
                # Do not send a malformed Bot API button if an unsupported button
                # type is introduced later; Pyrogram's original markup still works.
                item.pop("style", None)
                continue
            styled_row.append(item)
        inline_keyboard.append(styled_row)
    return {"inline_keyboard": inline_keyboard}


async def apply_button_styles(bot_token, chat_id, message_id, markup):
    """Use Bot API editMessageReplyMarkup to apply styles while preserving actions."""
    reply_markup = styled_reply_markup(markup)
    if not reply_markup or not any(reply_markup["inline_keyboard"]):
        return False
    endpoint = f"https://api.telegram.org/bot{bot_token}/editMessageReplyMarkup"
    payload = {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup}
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(endpoint, json=payload) as response:
                result = await response.json(content_type=None)
        if not result.get("ok"):
            log.warning("Telegram button styling was not applied (%s)", result.get("description", "API request failed"))
            return False
        return True
    except Exception as exc:
        # Keep the original Pyrogram keyboard functional if the optional style edit fails.
        log.warning("Telegram button styling request failed (%s)", type(exc).__name__)
        return False


def install_button_styles(client, bot_token):
    """Wrap Pyrogram send/edit calls so every emitted inline keyboard gets colors."""
    if getattr(client, "_button_styles_installed", False) or not bot_token:
        return

    for method_name in ("send_message", "edit_message_text", "edit_message_reply_markup"):
        original = getattr(client, method_name, None)
        if original is None:
            continue

        async def wrapped(*args, __original=original, __method_name=method_name, **kwargs):
            markup = kwargs.get("reply_markup")
            result = await __original(*args, **kwargs)
            if markup is not None:
                chat_id = getattr(getattr(result, "chat", None), "id", None)
                message_id = getattr(result, "id", None)
                if chat_id is None and args:
                    chat_id = args[0]
                if message_id is None and len(args) > 1 and __method_name != "send_message":
                    message_id = args[1]
                if chat_id is not None and message_id is not None:
                    await apply_button_styles(bot_token, chat_id, message_id, markup)
            return result

        setattr(client, method_name, wrapped)

    client._button_styles_installed = True
