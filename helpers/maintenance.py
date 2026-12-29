"""Bot maintenance mode, stored in MongoDB so it survives restarts.

When enabled, every non-admin message and callback is answered with a
maintenance notice and nothing else happens (no search, no delivery, no
command handling). Admins keep full access so they can turn it off again.
"""
import logging

from database.mongodb import MongoStore

store = MongoStore()
log = logging.getLogger(__name__)

DEFAULT_MESSAGE = (
    "🚧 Bot is under maintenance\n\n"
    "The bot is temporarily unavailable while maintenance work is in progress. "
    "Please try again after some time."
)


async def is_maintenance_on(active_store=None):
    """Return True when maintenance mode is enabled in MongoDB."""
    try:
        value = await (active_store or store).get("settings/maintenance_mode")
    except Exception:
        return False
    return value is True or str(value).strip().casefold() in {"true", "1", "on", "yes"}


async def set_maintenance(enabled, active_store=None):
    """Persist the maintenance flag and return the stored boolean."""
    await (active_store or store).set("settings/maintenance_mode", bool(enabled))
    return bool(enabled)


async def get_maintenance_message(active_store=None):
    """Return the admin-customised notice, or the default text."""
    try:
        value = await (active_store or store).get("settings/maintenance_message")
    except Exception:
        value = None
    text = str(value).strip() if value else ""
    return text[:1000] if text else DEFAULT_MESSAGE
