"""MongoDB-backed scheduling for automatically deleting delivered Telegram messages."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re
import time

from database.mongodb import MongoStore

store = MongoStore()
log = logging.getLogger(__name__)
MAX_SECONDS = 48 * 60 * 60
EPHEMERAL_MESSAGE_SECONDS = 10
_preserve_ephemeral_deletion = ContextVar("preserve_ephemeral_deletion", default=False)


@contextmanager
def preserve_ephemeral_messages():
    """Keep explicitly selected bot messages out of the short-lived deletion queue."""
    token = _preserve_ephemeral_deletion.set(True)
    try:
        yield
    finally:
        _preserve_ephemeral_deletion.reset(token)


def parse_delete_after(value):
    """Return seconds, or None for off. Accepts off or integer durations like 30m, 2h, 1d."""
    text = str(value).strip().casefold()
    if text in {"off", "disabled", "none", "0"}:
        return None
    match = re.fullmatch(r"([1-9]\d{0,4})\s*([mhd])", text)
    if not match:
        raise ValueError("Use a duration such as 30m, 2h, 1d, or off.")
    amount = int(match.group(1))
    seconds = amount * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if seconds > MAX_SECONDS:
        raise ValueError("The maximum automatic-delete duration is 48 hours.")
    return seconds


async def get_ephemeral_delay(active_store=None, default=EPHEMERAL_MESSAGE_SECONDS):
    """Return the admin-configured bot-message auto-delete delay in seconds.

    The value lives at ``settings/message_delete_seconds`` and is set from
    Bot settings. ``0`` means bot text messages are kept. Missing or invalid
    values fall back to ``default`` (10 seconds) so a bad setting can never
    break message sending.
    """
    try:
        raw = await (active_store or store).get("settings/message_delete_seconds")
    except Exception:
        return default
    if raw in (None, ""):
        return default
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        return default
    if seconds < 0 or seconds > MAX_SECONDS:
        return default
    return seconds


async def schedule_message(message, delay_seconds):
    if not delay_seconds:
        return None
    return await store.push("scheduled_deletions", {
        "chat_id": int(message.chat.id),
        "message_id": int(message.id),
        "delete_at": int(time.time()) + int(delay_seconds),
    })


async def schedule_ephemeral_message(message, delay_seconds=EPHEMERAL_MESSAGE_SECONDS):
    """Schedule a text message for deletion, resetting its deadline after edits."""
    if not delay_seconds:
        return None
    chat_id = int(message.chat.id)
    message_id = int(message.id)
    key = f"temporary_{chat_id}_{message_id}"
    await store.set(f"scheduled_deletions/{key}", {
        "chat_id": chat_id,
        "message_id": message_id,
        "delete_at": int(time.time()) + int(delay_seconds),
    })
    return key


def install_ephemeral_message_deletion(
    client,
    delay_seconds=EPHEMERAL_MESSAGE_SECONDS,
    exclude_chat_ids=None,
):
    """Schedule bot-sent or edited text messages for deletion after a short delay."""
    if getattr(client, "_ephemeral_message_deletion_installed", False):
        return
    excluded_chat_ids = {int(chat_id) for chat_id in (exclude_chat_ids or ())}

    for method_name in ("send_message", "edit_message_text"):
        original = getattr(client, method_name, None)
        if original is None:
            continue

        async def wrapped(*args, __original=original, __delay=delay_seconds, **kwargs):
            message = await __original(*args, **kwargs)
            if message is not None and getattr(message, "text", None):
                chat_id = getattr(getattr(message, "chat", None), "id", None)
                if _preserve_ephemeral_deletion.get() or chat_id in excluded_chat_ids:
                    return message
                effective_delay = __delay
                if effective_delay is None:
                    # Live admin setting (Bot settings -> message delete time).
                    effective_delay = await get_ephemeral_delay()
                if not effective_delay:
                    return message
                try:
                    await schedule_ephemeral_message(message, effective_delay)
                except Exception as exc:
                    log.warning("Could not schedule text-message auto-delete (%s)", type(exc).__name__)
            return message

        setattr(client, method_name, wrapped)

    client._ephemeral_message_deletion_installed = True
    client._ephemeral_message_excluded_chat_ids = excluded_chat_ids


async def deletion_worker(client, stop_event, interval=5):
    """Poll persisted queue; remove due messages and discard expired/invalid jobs."""
    while not stop_event.is_set():
        try:
            jobs = await store.get("scheduled_deletions") or {}
            now = int(time.time())
            for key, job in jobs.items() if isinstance(jobs, dict) else []:
                if not isinstance(job, dict):
                    await store.delete(f"scheduled_deletions/{key}")
                    continue
                try:
                    delete_at = int(job.get("delete_at", 0))
                    chat_id = int(job["chat_id"])
                    message_id = int(job["message_id"])
                except (TypeError, ValueError, KeyError):
                    await store.delete(f"scheduled_deletions/{key}")
                    continue
                if delete_at > now:
                    continue
                try:
                    await client.delete_messages(chat_id, message_id)
                except Exception as exc:
                    # Telegram only permits deletion within 48 hours; stale messages and
                    # already-deleted messages should not remain in the queue forever.
                    if now - delete_at < MAX_SECONDS:
                        continue
                await store.delete(f"scheduled_deletions/{key}")
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
