"""Idempotent channel media indexing into MongoDB."""
import logging

from pyrogram import filters
from database.mongodb import MongoStore
from helpers.parser import parse_filename
from helpers.validators import valid_file_message
from datetime import datetime, timezone
from database.files import index_file, store
from helpers.log_channel import send_log

log = logging.getLogger(__name__)


async def index_channel_message(message, persistence=None):
    """Persist a new media post when its channel is configured and enabled."""
    dbstore = persistence or store
    channels = await dbstore.get("database_channels") or {}
    channel = channels.get(str(message.chat.id))
    if not channel or not channel.get("enabled", True):
        return False
    media = valid_file_message(message)
    if not media:
        return False
    uid = media.file_unique_id
    caption = getattr(message, "caption", None) or ""
    # Telegram videos/audio often have no filename. Use the first caption line
    # as the searchable name instead of indexing them under an opaque file_id.
    caption_title = next((line.strip() for line in caption.splitlines() if line.strip()), "")
    name = getattr(media, "file_name", None) or caption_title or f"{getattr(media, 'file_id', 'media')}.bin"
    parsed = parse_filename(name)
    sender = getattr(message, "sender_chat", None)
    user = getattr(message, "from_user", None)
    source = {"channel_id": message.chat.id, "channel_title": getattr(message.chat, "title", None),
              "channel_username": getattr(message.chat, "username", None),
              "uploader_username": getattr(user, "username", None) or getattr(sender, "username", None) or getattr(message.chat, "username", None),
              "message_id": message.id, "date": getattr(message, "date", None).isoformat() if getattr(message, "date", None) else None,
              "caption": getattr(message, "caption", None), "file_id": media.file_id}
    record = {**parsed, "file_id": media.file_id, "file_unique_id": uid, "file_size": media.file_size,
              "caption": getattr(message, "caption", None) or "", "mime_type": getattr(media, "mime_type", None),
              "media_type": "document" if message.document else "video" if message.video else "audio",
              "source_channel_id": message.chat.id, "source_message_id": message.id, "sources": [source],
              "indexed_at": datetime.now(timezone.utc).isoformat()}
    indexed = await index_file(uid, record, persistence=dbstore)
    if indexed and parsed.get("classification") == "pending":
        await dbstore.set(f"pending_reviews/{uid}", {"file_unique_id": uid, "source": source, "original_filename": name, "record": record})
    return bool(indexed)


def register(app):
    # Process channel posts before group-0 catch-all text handlers (such as
    # title search), otherwise captioned channel media is consumed as a search.
    # NOTE: Pyrogram's filters.channel only matches broadcast CHANNEL chats.
    # A database "channel" configured as a supergroup/group (chat type
    # SUPERGROUP) would never reach this handler, so its files were silently
    # never saved and search reported them missing. Accept media posts from
    # any channel-like chat here; index_channel_message still verifies the
    # chat is a configured, enabled database channel before saving anything.
    @app.on_message(filters.channel | filters.group, group=-3)
    async def index(_, message):
        try:
            added = await index_channel_message(message)
        except Exception:
            # A failed save must be visible, not silent: log it and retry notify
            # log channel so the admin can re-post or re-index the file. The
            # reservation is released by index_file, so a re-post can retry.
            log.warning("Database-channel indexing failed for message %s in chat %s",
                        getattr(message, "id", "?"), getattr(getattr(message, "chat", None), "id", "?"),
                        exc_info=True)
            try:
                await send_log(app, f"⚠️ File indexing FAILED in {getattr(message.chat, 'title', message.chat.id)} (message {message.id}). Re-post the file to retry indexing.")
            except Exception:
                pass
            return
        if added:
            media = valid_file_message(message)
            caption = (getattr(message, "caption", None) or "Media file").splitlines()[0]
            title = getattr(media, "file_name", None) or caption
            await send_log(app, f"File indexed: {title[:180]} · {getattr(message.chat, 'title', message.chat.id)} · message {message.id}")
