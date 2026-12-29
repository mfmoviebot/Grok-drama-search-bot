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
                chat_id = int(message.chat.id)
                message_id = int(message.id)
                await store.set(f"index_retry_queue/{chat_id}_{message_id}", {
                    "chat_id": chat_id, "message_id": message_id, "attempts": 0,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "next_attempt_at": datetime.now(timezone.utc).isoformat(),
                })
            except Exception:
                log.warning("Could not persist indexing retry record", exc_info=True)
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


async def retry_failed_indexing(app, stop_event, *, interval=60, batch_size=8, max_attempts=5):
    """Retry a small bounded batch of failed channel posts without blocking searches."""
    import asyncio
    from datetime import timedelta
    while not stop_event.is_set():
        try:
            queue = await store.get("index_retry_queue") or {}
            now = datetime.now(timezone.utc)
            due = []
            for key, item in queue.items() if isinstance(queue, dict) else []:
                if not isinstance(item, dict):
                    continue
                try:
                    due_at = datetime.fromisoformat(str(item.get("next_attempt_at") or item.get("created_at")).replace("Z", "+00:00"))
                    if due_at.tzinfo is None:
                        due_at = due_at.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    due_at = now
                if due_at <= now:
                    due.append((str(key), item))
            for key, item in due[:max(1, batch_size)]:
                attempts = int(item.get("attempts", 0)) + 1
                chat_id, message_id = int(item.get("chat_id", 0)), int(item.get("message_id", 0))
                try:
                    source = await app.get_messages(chat_id, message_id)
                    if not source or getattr(source, "empty", False):
                        await store.delete(f"index_retry_queue/{key}")
                        continue
                    media = valid_file_message(source)
                    if not media:
                        await store.delete(f"index_retry_queue/{key}")
                        continue
                    existing = await store.get(f"files/{media.file_unique_id}")
                    if existing or await index_channel_message(source):
                        await store.delete(f"index_retry_queue/{key}")
                        try:
                            await send_log(app, f"Recovered failed file indexing for message {message_id} in channel {chat_id}.")
                        except Exception:
                            pass
                        continue
                    await store.delete(f"index_retry_queue/{key}")
                except Exception as exc:
                    if attempts >= max_attempts:
                        await store.update(f"index_retry_queue/{key}", {"attempts": attempts, "status": "failed", "last_error": type(exc).__name__})
                        await send_log(app, f"File indexing retry exhausted for message {message_id} in channel {chat_id}; check channel access or re-post the file.")
                    else:
                        delay = min(3600, 60 * (2 ** (attempts - 1)))
                        await store.update(f"index_retry_queue/{key}", {"attempts": attempts, "last_error": type(exc).__name__, "next_attempt_at": (now + timedelta(seconds=delay)).isoformat()})
        except Exception as exc:
            log.warning("Index retry worker failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
