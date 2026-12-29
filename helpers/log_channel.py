"""Best-effort delivery of operational events to the configured Telegram log channel."""
from database.mongodb import MongoStore
from pyrogram.enums import ParseMode

store = MongoStore()


async def send_log(client, text, persistence=None):
    """Send an operational log message when a destination is configured.

    Logging failures are intentionally swallowed so an unavailable log channel
    cannot interrupt indexing or scanning work.
    """
    db = persistence or store
    try:
        destination = await db.get("settings/log_channel_id")
        if destination:
            await client.send_message(int(destination), str(text), parse_mode=ParseMode.DISABLED)
            return True
    except Exception:
        return False
    return False
