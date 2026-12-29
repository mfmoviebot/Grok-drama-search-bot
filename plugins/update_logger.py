"""Forward all incoming Telegram message and callback updates to the Log Channel."""
from pyrogram import filters

from helpers.log_channel import send_log


def _identity(user):
    if not user:
        return "Unknown actor"
    name = " ".join(
        part for part in (getattr(user, "first_name", None), getattr(user, "last_name", None))
        if part
    ).strip() or "Unknown"
    username = f"@{user.username}" if getattr(user, "username", None) else "no username"
    return f"{name} · {username} · ID {user.id}"


def register(app):
    """Register low-priority catch-all handlers so feature handlers run first."""
    @app.on_message(filters.all, group=99)
    async def log_message_update(client, message):
        user = getattr(message, "from_user", None)
        sender_chat = getattr(message, "sender_chat", None)
        identity = _identity(user) if user else (
            f"Channel {getattr(sender_chat, 'title', 'unknown')} · ID {sender_chat.id}"
            if sender_chat else "Unknown actor"
        )
        chat = getattr(message, "chat", None)
        chat_info = f"chat {getattr(chat, 'title', getattr(chat, 'id', 'unknown'))} ({getattr(chat, 'id', 'unknown')})"
        text = getattr(message, "text", None) or getattr(message, "caption", None)
        if not text:
            media = next((kind for kind in ("document", "video", "audio", "photo", "animation", "voice", "video_note", "sticker") if getattr(message, kind, None)), None)
            text = f"<no text; {media or 'service'} update>"
        await send_log(client, f"Telegram message update from {identity} in {chat_info}: {text}")

    @app.on_callback_query(filters.all, group=99)
    async def log_callback_update(client, query):
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None) if message else None
        chat_info = f"chat {getattr(chat, 'title', getattr(chat, 'id', 'unknown'))} ({getattr(chat, 'id', 'unknown')})" if chat else "inline message"
        await send_log(client, f"Telegram callback update from {_identity(getattr(query, 'from_user', None))} in {chat_info}: {getattr(query, 'data', None) or '<no callback data>'}")
