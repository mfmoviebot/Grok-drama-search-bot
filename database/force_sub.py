"""Persistence for channels users must join before receiving indexed files."""
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit
from database.mongodb import MongoStore

store = MongoStore()


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def normalize_force_sub_url(value):
    """Validate and normalize a Telegram channel invite/public URL."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.startswith("t.me/"):
        raw = "https://" + raw
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or host not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"} or not parsed.path.strip("/"):
        raise ValueError("Use a Telegram join URL such as https://t.me/+invite_link.")
    return urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, parsed.fragment))


def parse_force_sub_input(text):
    """Parse ``channel_id_or_username [telegram_join_url]`` admin input."""
    parts = str(text or "").strip().split(maxsplit=1)
    if not parts:
        raise ValueError("Enter a channel ID or username.")
    reference = parts[0]
    invite_link = normalize_force_sub_url(parts[1]) if len(parts) == 2 else None
    if len(parts) == 2 and not invite_link:
        raise ValueError("The optional second value must be a Telegram join URL.")
    return reference, invite_link


def force_sub_chat_reference(reference):
    """Convert a user-provided numeric channel ID or username to get_chat input."""
    value = str(reference).strip()
    if value.lstrip("-").isdigit():
        return int(value)
    if value.startswith(("@", "http://", "https://", "t.me/")):
        return value
    return "@" + value


async def list_force_sub_channels():
    value = await store.get("force_sub_channels")
    return value if isinstance(value, dict) else {}


async def save_force_sub_channel(channel_id, title, username=None, invite_link=None):
    key = str(int(channel_id))
    await store.update("force_sub_channels/" + key, {
        "channel_id": int(channel_id),
        "title": str(title or key)[:120],
        "username": str(username).lstrip("@") if username else None,
        "invite_link": invite_link,
        "enabled": True,
        "updated_at": utcnow(),
    })


async def remove_force_sub_channel(channel_id):
    await store.delete("force_sub_channels/" + str(channel_id))
