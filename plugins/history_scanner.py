"""Admin-controlled, checkpointed indexing of historical Telegram channel media.

Scanning uses Pyrogram's async ``get_chat_history`` iterator. It does not bypass
Telegram access restrictions, recover deleted posts, or guarantee instant stop of
an in-flight Telegram/database request.
"""
import asyncio
import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from pyrogram import StopPropagation, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from database.mongodb import MongoStore
from database.history import add_log, get_logs, get_scan, save_scan
from helpers.parser import parse_filename
from helpers.validators import valid_file_message
from database.files import index_file
from helpers.permissions import is_admin as has_admin_access
from helpers.log_channel import send_log
from helpers.peers import call_with_peer_warmup, ensure_peer

log = logging.getLogger(__name__)
store = MongoStore()


def _media_record(message, media):
    uid = getattr(media, "file_unique_id", None)
    if not uid:
        return None
    caption = getattr(message, "caption", None) or ""
    caption_name = next((line.strip() for line in caption.splitlines() if line.strip()), "")
    name = getattr(media, "file_name", None) or caption_name or f"{getattr(media, 'file_id', 'media')}.bin"
    return {
        **parse_filename(name),
        "file_id": media.file_id,
        "file_unique_id": uid,
        "file_size": getattr(media, "file_size", None),
        "caption": caption,
        "mime_type": getattr(media, "mime_type", None),
        "media_type": "document" if getattr(message, "document", None) else "video" if getattr(message, "video", None) else "audio",
        "source_channel_id": message.chat.id,
        "source_message_id": message.id,
        "source_channel_title": getattr(message.chat, "title", None),
        "indexed_at": datetime.now(timezone.utc).isoformat(),
    }


def channel_reference(value):
    """Normalize t.me post URLs, usernames, or raw IDs for ``get_chat``."""
    value = value.strip()
    if value.startswith(("https://", "http://")):
        parsed = urlparse(value)
        host = parsed.netloc.lower().split(":", 1)[0]
        parts = [part for part in parsed.path.split("/") if part]
        if host not in ("t.me", "www.t.me", "telegram.me", "www.telegram.me"):
            return value
        if parts and parts[0] == "c" and len(parts) >= 2 and parts[1].isdigit():
            return int("-100" + parts[1])
        if parts and parts[0] not in ("joinchat", "+") and not parts[0].startswith("+"):
            return "@" + parts[0].lstrip("@")
        return value
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value if value.startswith("@") else "@" + value


def parse_message_link(value):
    """Return (channel reference, message id) for a Telegram channel post link."""
    parsed = urlparse((value or "").strip())
    host = parsed.netloc.lower().split(":", 1)[0]
    if host not in ("t.me", "www.t.me", "telegram.me", "www.telegram.me"):
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or not parts[-1].isdigit() or int(parts[-1]) <= 0:
        return None
    if parts[0] == "c" and len(parts) >= 3 and parts[1].isdigit():
        return int("-100" + parts[1]), int(parts[-1])
    if parts[0].startswith("+") or parts[0] == "joinchat" or not re.fullmatch(r"[A-Za-z0-9_]{5,}", parts[0]):
        return None
    return "@" + parts[0], int(parts[-1])


class HistoryScanner:
    """Owns one cancellable scan per channel for this process."""
    def __init__(self, client, persistence=store):
        self.client = client
        self.store = persistence
        self.tasks = {}
        self.cancel_events = {}

    async def start(self, chat, resume=False, end_message_id=None, progress_message=None):
        cid = str(chat.id)
        running = self.tasks.get(cid)
        if running and not running.done():
            return False, "A scan is already running for this channel."
        previous = await get_scan(cid) if resume else None
        if resume and end_message_id is None and previous:
            end_message_id = previous.get("end_message_id")
        offset_id = int((previous or {}).get("checkpoint_message_id") or 0) if resume else 0
        self.cancel_events[cid] = asyncio.Event()
        await save_scan(cid, {"channel_id": chat.id, "title": getattr(chat, "title", str(chat.id)), "status": "running", "checkpoint_message_id": offset_id, "end_message_id": end_message_id, "processed": int((previous or {}).get("processed") or 0), "media_found": int((previous or {}).get("media_found") or 0), "indexed": int((previous or {}).get("indexed") or 0), "started_by": (previous or {}).get("started_by"), "error": None})
        self.tasks[cid] = asyncio.create_task(self._run(chat, offset_id, end_message_id, progress_message))
        await send_log(self.client, f"History scan started: {getattr(chat, 'title', cid)} ({cid}); ending at message {end_message_id or 'latest'}.")
        return True, "History scan started. Use /history_status to check progress."

    async def cancel(self, channel_id):
        cid = str(channel_id)
        event = self.cancel_events.get(cid)
        task = self.tasks.get(cid)
        if not task or task.done() or event is None:
            return False
        event.set()
        return True

    async def _run(self, chat, offset_id, end_message_id=None, progress_message=None):
        if end_message_id is not None:
            await self._run_link_batches(chat, end_message_id, progress_message)
            return
        cid = str(chat.id)
        event = self.cancel_events[cid]
        state = await get_scan(cid) or {}
        processed = int(state.get("processed") or 0)
        indexed = int(state.get("indexed") or 0)
        media_found = int(state.get("media_found") or 0)
        checkpoint = offset_id
        since_checkpoint = 0
        try:
            # Pyrogram exposes history as an async iterator; offset_id resumes before
            # the last durably checkpointed message (newer messages aren't rescanned).
            async for message in self.client.get_chat_history(chat.id, offset_id=offset_id):
                if event.is_set():
                    await save_scan(cid, {"status": "cancelled", "checkpoint_message_id": checkpoint, "processed": processed, "media_found": media_found, "indexed": indexed})
                    await add_log(cid, f"Cancelled at message {checkpoint}; processed={processed}, media_found={media_found}, indexed={indexed}.")
                    await send_log(self.client, f"History scan cancelled: {getattr(chat, 'title', cid)} ({cid}); processed {processed}, media files {media_found}, newly indexed {indexed}.")
                    return
                message_checkpoint = int(message.id)
                if end_message_id is not None and message_checkpoint > end_message_id:
                    processed += 1
                    checkpoint = message_checkpoint
                    continue
                media = valid_file_message(message)
                if media:
                    media_found += 1
                    record = _media_record(message, media)
                    if record:
                        try:
                            async def persist():
                                return await index_file(record["file_unique_id"], record, persistence=self.store)
                            # One file per write; retry transient failures before moving
                            # the durable checkpoint past this message.
                            inserted = await self.store.retry(persist, attempts=5)
                            if inserted:
                                indexed += 1
                                if record.get("classification") == "pending":
                                    await self.store.set(f"pending_reviews/{record['file_unique_id']}", {"file_unique_id": record["file_unique_id"], "source": {"channel_id": message.chat.id, "message_id": message.id}, "original_filename": record.get("original_filename"), "record": record})
                        except Exception as exc:
                            log.warning("History item persistence failed for channel %s message %s: %s", cid, message.id, exc)
                            await save_scan(cid, {"status": "failed", "checkpoint_message_id": checkpoint, "processed": processed, "media_found": max(0, media_found - 1), "indexed": indexed, "error": type(exc).__name__, "retry_from_message_id": message_checkpoint})
                            await add_log(cid, f"Indexing paused at message {message_checkpoint}; MongoDB save failed after 5 attempts: {type(exc).__name__}. Resume to retry this file.")
                            await send_log(self.client, f"History indexing paused at message {message_checkpoint}: database save failed after retries. Resume indexing to retry this file.")
                            return
                processed += 1
                checkpoint = message_checkpoint
                since_checkpoint += 1
                if since_checkpoint >= 25:
                    await save_scan(cid, {"status": "running", "checkpoint_message_id": checkpoint, "processed": processed, "media_found": media_found, "indexed": indexed})
                    since_checkpoint = 0
            status = "completed"
            await save_scan(cid, {"status": status, "checkpoint_message_id": checkpoint, "processed": processed, "media_found": media_found, "indexed": indexed, "completed_at": datetime.now(timezone.utc).isoformat()})
            await add_log(cid, f"Completed history scan; processed={processed}, media_found={media_found}, newly indexed={indexed}.")
            await send_log(self.client, f"History scan completed: {getattr(chat, 'title', cid)} ({cid}); processed {processed}, media files {media_found}, newly indexed {indexed}.")
        except asyncio.CancelledError:
            await save_scan(cid, {"status": "cancelled", "checkpoint_message_id": checkpoint, "processed": processed, "media_found": media_found, "indexed": indexed})
            await send_log(self.client, f"History scan cancelled: {getattr(chat, 'title', cid)} ({cid}); processed {processed}, media files {media_found}, newly indexed {indexed}.")
            raise
        except Exception as exc:
            log.exception("History scan failed for channel %s", cid)
            await save_scan(cid, {"status": "failed", "checkpoint_message_id": checkpoint, "processed": processed, "media_found": media_found, "indexed": indexed, "error": type(exc).__name__})
            await add_log(cid, f"Scan failed at message {checkpoint}: {type(exc).__name__}.")
            await send_log(self.client, f"History scan failed: {getattr(chat, 'title', cid)} ({cid}) at message {checkpoint}: {type(exc).__name__}.")

    @staticmethod
    def _progress_text(state):
        total = max(0, int(state.get("end_message_id") or 0))
        processed = max(0, int(state.get("processed") or 0))
        percent = min(100.0, (processed / total * 100) if total else 100.0)
        filled = min(10, int(percent / 10))
        bar = "█" * filled + "▒" * (10 - filled)
        status = str(state.get("status") or "unknown").upper()
        return (f"📊 History Indexing · {status}\n{bar} {percent:.1f}%\n"
                f"💬 Total Messages: {total:,}\n📥 Processed: {processed:,}\n"
                f"📁 Media Found: {int(state.get('media_found') or 0):,}\n"
                f"💾 Newly Saved: {int(state.get('indexed') or 0):,}\n"
                f"🔄 Duplicates: {int(state.get('duplicates') or 0):,}\n"
                f"🗑️ Deleted: {int(state.get('deleted') or 0):,}\n"
                f"📴 Non-media: {int(state.get('no_media') or 0) + int(state.get('unsupported') or 0):,}\n"
                f"⚠️ Errors: {int(state.get('errors') or 0):,}\n"
                f"📍 Checkpoint: {int(state.get('checkpoint_message_id') or 0):,}")

    async def _run_link_batches(self, chat, end_message_id, progress_message=None):
        """Import message IDs end..1 in 200-ID batches, newest file first."""
        cid = str(chat.id)
        event = self.cancel_events[cid]
        state = await get_scan(cid) or {}
        total_messages = max(0, int(end_message_id))
        current = int(state.get("checkpoint_message_id") or 0)
        processed = int(state.get("processed") or 0)
        media_found = int(state.get("media_found") or 0)
        indexed = int(state.get("indexed") or 0)
        duplicate = int(state.get("duplicates") or 0)
        deleted = int(state.get("deleted") or 0)
        no_media = int(state.get("no_media") or 0)
        unsupported = int(state.get("unsupported") or 0)
        errors = int(state.get("errors") or 0)
        batch_size = 200

        started_at = datetime.now(timezone.utc)
        remaining_messages = max(0, total_messages - current)
        total_batches = max(1, (remaining_messages + batch_size - 1) // batch_size)

        async def report(status, batch_number=0):
            await save_scan(cid, {"status": status, "scan_mode": "message_link", "end_message_id": total_messages,
                                  "checkpoint_message_id": current, "processed": processed, "media_found": media_found,
                                  "indexed": indexed, "duplicates": duplicate, "deleted": deleted,
                                  "no_media": no_media, "unsupported": unsupported, "errors": errors})
            if progress_message:
                elapsed_seconds = max(0.001, (datetime.now(timezone.utc) - started_at).total_seconds())
                eta_seconds = int(max(0, total_messages - processed) * elapsed_seconds / max(1, processed))
                eta = f"{eta_seconds // 3600}h {eta_seconds % 3600 // 60}m {eta_seconds % 60}s"
                text = (f"📊 Indexing {'completed' if status == 'completed' else 'Progress'}\n"
                        f"📦 Batch No: {batch_number}/{total_batches}\n"
                        f"{self._progress_text({'status': status, 'end_message_id': total_messages, 'processed': processed, 'media_found': media_found, 'indexed': indexed, 'duplicates': duplicate, 'deleted': deleted, 'no_media': no_media, 'unsupported': unsupported, 'errors': errors, 'checkpoint_message_id': current})}\n"
                        f"⏱️ Elapsed: {int(elapsed_seconds) // 60}m {int(elapsed_seconds) % 60}s · ETA: {eta}")
                buttons = [[InlineKeyboardButton("🔄 Refresh", callback_data=f"scan:refresh:{cid}")]]
                if status == "running":
                    buttons[0].append(InlineKeyboardButton("⏹ Cancel", callback_data=f"scan:cancel:{cid}"))
                try:
                    await progress_message.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons))
                except Exception:
                    pass

        try:
            first_id = current - 1 if current else total_messages
            for batch_number, start_id in enumerate(range(first_id, 0, -batch_size), start=1):
                if event.is_set():
                    await report("cancelled", batch_number - 1)
                    await add_log(cid, f"Cancelled link index at message {current}; processed={processed}, indexed={indexed}.")
                    await send_log(self.client, f"Message-link index cancelled: {getattr(chat, 'title', cid)} ({cid}); processed {processed}/{total_messages}, media {media_found}, saved {indexed}.")
                    return
                end_id = max(1, start_id - batch_size + 1)
                message_ids = list(range(start_id, end_id - 1, -1))
                try:
                    async def fetch_batch():
                        return await call_with_peer_warmup(
                            self.client, chat.id,
                            lambda ids=list(message_ids): self.client.get_messages(chat.id, ids),
                        )
                    messages = await self.store.retry(fetch_batch, attempts=3)
                    if not isinstance(messages, list):
                        messages = [messages]
                    by_id = {int(item.id): item for item in messages
                             if item is not None and getattr(item, "id", None) is not None}
                except Exception as exc:
                    # Do not advance the checkpoint over a batch we could not
                    # fetch. Mark it failed so Resume retries this exact range.
                    await add_log(cid, f"Fetch failed for messages {start_id}-{end_id} after retries: {type(exc).__name__}.")
                    await report("failed", batch_number - 1)
                    await save_scan(cid, {"error": type(exc).__name__, "retry_from_message_id": start_id})
                    await send_log(self.client, f"History index paused at message {start_id}: Telegram fetch failed after retries ({type(exc).__name__}). Resume to retry this batch.")
                    return

                # Save each file individually. A bad file is logged and skipped;
                # it must not terminate the rest of the channel scan.
                for message_id in message_ids:
                    if event.is_set():
                        await report("cancelled", batch_number - 1)
                        await send_log(self.client, f"Message-link index cancelled: {getattr(chat, 'title', cid)} ({cid}); processed {processed}/{total_messages}, saved {indexed}.")
                        return
                    item = by_id.get(message_id)
                    if not item or getattr(item, "empty", False):
                        deleted += 1
                        processed += 1
                        current = message_id
                        continue
                    media = valid_file_message(item)
                    if not media:
                        no_media += 1
                        processed += 1
                        current = message_id
                        continue
                    media_found += 1
                    record = _media_record(item, media)
                    if not record:
                        unsupported += 1
                        processed += 1
                        current = message_id
                        continue
                    try:
                        async def persist_one():
                            return await index_file(record["file_unique_id"], record, persistence=self.store)
                        inserted = await self.store.retry(persist_one, attempts=3)
                        if inserted:
                            indexed += 1
                            if record.get("classification") == "pending":
                                await self.store.set(
                                    f"pending_reviews/{record['file_unique_id']}",
                                    {"file_unique_id": record["file_unique_id"],
                                     "source": {"channel_id": item.chat.id, "message_id": item.id},
                                     "original_filename": record.get("original_filename"),
                                     "record": record},
                                )
                        else:
                            duplicate += 1
                    except Exception as exc:
                        errors += 1
                        log.exception("History item persistence failed for channel %s message %s", cid, message_id)
                        await add_log(cid, f"Indexing paused at message {message_id}; MongoDB save failed after retries: {type(exc).__name__}. Resume to retry this file.")
                        await report("failed", batch_number - 1)
                        await save_scan(cid, {"error": type(exc).__name__, "retry_from_message_id": message_id})
                        await send_log(self.client, f"Message-link indexing paused at message {message_id}: database save failed after retries. Resume indexing to retry this file.")
                        return
                    processed += 1
                    current = message_id
                    # Persist progress frequently so a restart loses little work.
                    if processed % 25 == 0:
                        await report("running", batch_number)
                await report("running", batch_number)
            await report("completed", total_batches)
            await save_scan(cid, {"completed_at": datetime.now(timezone.utc).isoformat()})
            await add_log(cid, f"Completed link index; processed={processed}, media_found={media_found}, indexed={indexed}, duplicates={duplicate}, deleted={deleted}, unsupported={unsupported}, errors={errors}.")
            await send_log(self.client, f"Message-link index completed: {getattr(chat, 'title', cid)} ({cid}); processed {processed}/{total_messages}, media {media_found}, saved {indexed}, duplicates {duplicate}, errors {errors}.")
        except asyncio.CancelledError:
            await report("cancelled")
            await send_log(self.client, f"Message-link index cancelled: {getattr(chat, 'title', cid)} ({cid}); processed {processed}/{total_messages}, saved {indexed}.")
            raise
        except Exception as exc:
            log.exception("Message-link index failed for channel %s", cid)
            await report("failed")
            await save_scan(cid, {"error": type(exc).__name__})
            await add_log(cid, f"Message-link index failed at message {current}: {type(exc).__name__}.")
            await send_log(self.client, f"Message-link index failed: {getattr(chat, 'title', cid)} ({cid}) at message {current}: {type(exc).__name__}.")


def register(app, cfg):
    scanner = HistoryScanner(app)

    async def is_admin(user):
        return bool(user and await has_admin_access(user.id, cfg.owner_id, cfg.admin_ids))

    async def allowed(message):
        if await is_admin(getattr(message, "from_user", None)):
            return True
        await message.reply_text("Not authorized.")
        return False

    async def resolve(chat_ref):
        return await app.get_chat(channel_reference(chat_ref))

    async def start_from_link(message, link):
        if not await allowed(message):
            raise StopPropagation
        parsed_link = parse_message_link(link)
        if not parsed_link:
            return await message.reply_text("Send a Telegram channel post link, for example: https://t.me/c/1234567890/134721")
        chat_ref, end_message_id = parsed_link
        try:
            chat = await app.get_chat(chat_ref)
            # Warm the peer first: right after a restart a bare numeric-ID
            # get_messages call can fail even though the bot is still an
            # admin in the channel.
            await ensure_peer(app, chat.id)
            target = await call_with_peer_warmup(
                app, chat.id,
                lambda: app.get_messages(chat.id, end_message_id),
            )
            if not target or getattr(target, "empty", False):
                return await message.reply_text("That post could not be found. Check the link and make sure the bot can access the channel.")
            user_id = message.from_user.id if message.from_user else 0
            await message.reply_text(
                f"Start indexing {getattr(chat, 'title', chat.id)} ({chat.id}) through message {end_message_id}?\n"
                f"The reference indexer will inspect message IDs 1–{end_message_id}, save supported files, and report progress.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Start indexing", callback_data=f"linkscan:start:{chat.id}:{end_message_id}:{user_id}")],
                    [InlineKeyboardButton("Cancel", callback_data=f"linkscan:cancel:{chat.id}:{end_message_id}:{user_id}")],
                ]),
            )
        except Exception:
            await message.reply_text("Could not access that channel. Add the bot as an administrator and check that it can read channel history.")

    @app.on_message(filters.private & filters.text, group=-4)
    async def message_link_index(_, message):
        text = (getattr(message, "text", "") or "").strip()
        if parse_message_link(text):
            user = getattr(message, "from_user", None)
            name = " ".join(part for part in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if part).strip() or "Unknown"
            username = f"@{user.username}" if getattr(user, "username", None) else "no username"
            await send_log(_, f"Telegram message update from {name} · {username} · ID {getattr(user, 'id', 'unknown')}: {text}")
            await start_from_link(message, text)
            raise StopPropagation

    @app.on_callback_query(filters.regex(r"^linkscan:(start|cancel):(-?\d+):(\d+):(\d+)$"))
    async def link_scan_decision(_, query):
        action, cid, end_id, requester = query.matches[0].groups()
        if not await has_admin_access(query.from_user.id, cfg.owner_id, cfg.admin_ids):
            return await query.answer("Not authorized.", show_alert=True)
        if str(query.from_user.id) != requester:
            return await query.answer("Only the admin who submitted this link can start or cancel this scan.", show_alert=True)
        if action == "cancel":
            await query.message.edit_text("Indexing cancelled.")
            return await query.answer("Cancelled")
        try:
            chat = await resolve(cid)
            ok, text = await scanner.start(chat, end_message_id=int(end_id), progress_message=query.message)
            if not ok:
                return await query.answer(text, show_alert=True)
            await query.message.edit_text(f"Starting index of {getattr(chat, 'title', cid)} through message {end_id}…")
            await query.answer("Indexing started")
        except Exception:
            await query.answer("Could not start indexing. Check bot access and try again.", show_alert=True)

    @app.on_callback_query(filters.regex(r"^scan:refresh:(-?\d+)$"))
    async def refresh_link_scan(_, query):
        if not await has_admin_access(query.from_user.id, cfg.owner_id, cfg.admin_ids):
            return await query.answer("Not authorized.", show_alert=True)
        cid = query.matches[0].group(1)
        state = await get_scan(cid)
        if not state:
            return await query.answer("No scan status found.", show_alert=True)
        text = scanner._progress_text(state)
        buttons = [[InlineKeyboardButton("🔄 Refresh", callback_data=f"scan:refresh:{cid}")]]
        if state.get("status") == "running":
            buttons[0].append(InlineKeyboardButton("⏹ Cancel", callback_data=f"scan:cancel:{cid}"))
        try:
            await query.message.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons))
        except Exception:
            pass
        await query.answer("Progress refreshed")

    @app.on_callback_query(filters.regex(r"^scan:cancel:(-?\d+)$"))
    async def cancel_link_scan(_, query):
        if not await has_admin_access(query.from_user.id, cfg.owner_id, cfg.admin_ids):
            return await query.answer("Not authorized.", show_alert=True)
        done = await scanner.cancel(query.matches[0].group(1))
        await query.answer("Cancellation requested" if done else "No active scan.", show_alert=not done)

    @app.on_message(filters.command("history"))
    async def history(_, message):
        args = getattr(message, "command", [])
        if len(args) < 2:
            if not await is_admin(getattr(message, "from_user", None)):
                return
            return await message.reply_text("Usage: /history channel_link_or_username_or_id")
        if not await allowed(message):
            return
        try:
            parsed_link = parse_message_link(args[1])
            if parsed_link:
                chat = await resolve(str(parsed_link[0]))
                endpoint = parsed_link[1]
            else:
                chat, endpoint = await resolve(args[1]), None
            channels = await store.get("database_channels") or {}
            if str(chat.id) not in channels:
                return await message.reply_text("Channel is not configured in the bot's database channel list. Add it with /addchannel first.")
            if not channels[str(chat.id)].get("enabled", True):
                return await message.reply_text("History scan is unavailable while this channel is disabled.")
            ok, text = await scanner.start(chat, end_message_id=endpoint)
            if ok:
                state = await get_scan(str(chat.id)) or {}
                await save_scan(str(chat.id), {"started_by": message.from_user.id if message.from_user else None})
            await message.reply_text(text)
        except Exception:
            await message.reply_text("Could not access that channel. The bot must have permission to read its history.")

    @app.on_message(filters.command("save_db"))
    async def save_db(_, message):
        if not await allowed(message): return
        configured = await store.get("database_channels") or {}
        enabled = [(cid, item) for cid, item in configured.items() if isinstance(item, dict) and item.get("enabled", True)]
        if not enabled:
            return await message.reply_text("No enabled database channels are registered. Add one with /addchannel first.")
        buttons = [[InlineKeyboardButton(str(item.get("title") or cid)[:55], callback_data=f"scan:start:{cid}")] for cid, item in enabled[:40]]
        await message.reply_text("Choose a registered database channel to import:", reply_markup=InlineKeyboardMarkup(buttons))

    @app.on_callback_query(filters.regex(r"^scan:start:(-?\d+)$"))
    async def start_selected_db(_, query):
        if not await has_admin_access(query.from_user.id, cfg.owner_id, cfg.admin_ids):
            return await query.answer("Not authorized.", show_alert=True)
        cid = query.matches[0].group(1)
        configured = await store.get("database_channels") or {}
        item = configured.get(str(cid))
        if not isinstance(item, dict) or not item.get("enabled", True):
            return await query.answer("Channel is missing or disabled.", show_alert=True)
        try:
            chat = await resolve(cid)
            ok, text = await scanner.start(chat)
            if ok: await save_scan(str(chat.id), {"started_by": query.from_user.id})
            await query.message.edit_text(text)
            await query.answer("Import started" if ok else "Already running", show_alert=not ok)
        except Exception:
            await query.answer("Could not read this channel. Check bot permissions.", show_alert=True)

    @app.on_message(filters.command("history_status"))
    async def status(_, message):
        if not await allowed(message): return
        args = getattr(message, "command", [])
        if len(args) > 1:
            try: chat = await resolve(args[1]); scans = {str(chat.id): await get_scan(str(chat.id))}
            except Exception: return await message.reply_text("Could not resolve channel.")
        else:
            scans = await store.get("history_scans") or {}
        if not scans:
            return await message.reply_text("No history scan records.")
        text = "\n".join(f"{v.get('title', cid)} ({cid}): {v.get('status', 'unknown')} · processed {v.get('processed', 0)}/{v.get('end_message_id', '—')} · media {v.get('media_found', 0)} · saved {v.get('indexed', 0)} · duplicates {v.get('duplicates', 0)} · deleted {v.get('deleted', 0)} · non-media {v.get('no_media', 0) + v.get('unsupported', 0)} · errors {v.get('errors', 0)} · checkpoint {v.get('checkpoint_message_id', 0)}" for cid, v in scans.items() if v)
        await message.reply_text(text or "No history scan records.")

    @app.on_message(filters.command("history_cancel"))
    async def cancel(_, message):
        if not await allowed(message): return
        args = getattr(message, "command", [])
        if len(args) < 2: return await message.reply_text("Usage: /history_cancel channel_link_or_username_or_id")
        try: chat = await resolve(args[1])
        except Exception: return await message.reply_text("Could not resolve channel.")
        done = await scanner.cancel(chat.id)
        await message.reply_text("Cancellation requested; the scan will stop at the next message boundary." if done else "No active scan for that channel in this bot process.")

    @app.on_message(filters.command("history_resume"))
    async def resume(_, message):
        if not await allowed(message): return
        args = getattr(message, "command", [])
        if len(args) < 2: return await message.reply_text("Usage: /history_resume channel_link_or_username_or_id")
        try:
            chat = await resolve(args[1])
            state = await get_scan(str(chat.id))
            if not state or state.get("status") not in ("cancelled", "failed", "running"):
                return await message.reply_text("No resumable scan checkpoint exists.")
            ok, text = await scanner.start(chat, resume=True)
            if ok: await save_scan(str(chat.id), {"started_by": message.from_user.id if message.from_user else None})
            await message.reply_text(text)
        except Exception: await message.reply_text("Could not resume history scan; verify bot access and try again.")

    @app.on_message(filters.command("history_logs"))
    async def logs(_, message):
        if not await allowed(message): return
        args = getattr(message, "command", [])
        if len(args) < 2: return await message.reply_text("Usage: /history_logs channel_link_or_username_or_id")
        try: chat = await resolve(args[1])
        except Exception: return await message.reply_text("Could not resolve channel.")
        entries = await get_logs(chat.id, 10)
        text = "\n".join(f"{x.get('created_at', '')}: {x.get('message', '')}" for x in entries)
        await message.reply_text(text or "No history scan logs.")

    return scanner
