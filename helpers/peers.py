"""Peer warm-up for Pyrogram after a restart.

Pyrogram keeps resolved peers (channels/groups) in an in-memory cache that
is lost on every restart. Right after a restart, calls that use a bare
numeric channel ID (``get_chat_member``, ``get_messages``,
``get_chat_history``) can fail with PeerIdInvalid / "could not access"
even though the bot is still an admin and the user has still joined —
until the peer happens to be resolved again. Re-adding the bot as an
admin "fixed" it only because that generates fresh updates that
re-populate the cache.

``ensure_peer`` resolves the chat through ``get_chat`` first (which
accepts IDs/usernames and fills the cache) and retries once, so callers
do not need a restart-time re-add. When a public username is known it is
tried first: resolving a bare numeric channel ID with an empty cache
calls ``channels.GetChannels`` with ``access_hash=0``, which Telegram
rejects (ValueError) for channels the bot cannot otherwise reference,
whereas ``contacts.ResolveUsername`` succeeds for public channels and
populates the peer cache with a valid access hash.
"""
import logging

log = logging.getLogger(__name__)

# Errors that mean "peer not in cache yet" rather than a real access problem.
_PEER_ERRORS = {
    "peeridinvalid",
    "peer_id_invalid",
    "inputpeerinvalid",
    "chatidinvalid",
    "chat_id_invalid",
    "channelinvalid",
    "channel_invalid",
    "channelidinvalid",
    "channel_id_invalid",
}


def is_peer_error(exc):
    """True when the exception looks like an unresolved-peer failure."""
    name = type(exc).__name__.lower()
    if name in _PEER_ERRORS:
        return True
    message = str(exc).lower()
    return "peer" in message and ("invalid" in message or "not found" in message)


async def ensure_peer(client, chat_id, username=None):
    """Resolve ``chat_id`` so later calls with the numeric ID succeed.

    Tries the public username first when available (see module docstring),
    then the numeric ID. Returns the resolved chat, or raises the last
    error if the peer truly cannot be resolved.
    """
    errors = []
    candidates = []
    if username:
        handle = str(username).strip().lstrip("@")
        if handle:
            candidates.append("@" + handle)
    if chat_id is not None and str(chat_id) not in candidates:
        candidates.append(chat_id)
    for candidate in candidates:
        try:
            return await client.get_chat(candidate)
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise errors[-1]
    raise ValueError("ensure_peer needs a chat_id or username")


async def ensure_user_peer(client, user_id):
    """Resolve a user peer so BotCommand scopes / member checks can use it.

    ``resolve_peer`` for a bare user ID fetches the user with
    ``access_hash=0``; that succeeds only for users Telegram will return
    without a hash. Warming via ``get_chat`` first keeps later
    ``BotCommandScopeChatMember`` / ``get_chat_member`` calls working
    after a restart. Raises the original error on failure; callers that
    only *try* to warm a peer should catch it.
    """
    return await client.get_chat(int(user_id))


async def call_with_peer_warmup(client, chat_id, operation):
    """Run ``operation()``; on a peer-cache error, warm the peer and retry once."""
    try:
        return await operation()
    except Exception as exc:
        if not is_peer_error(exc):
            raise
        log.info("Peer warm-up retry for chat %s after %s", chat_id, type(exc).__name__)
        await ensure_peer(client, chat_id)
        return await operation()
