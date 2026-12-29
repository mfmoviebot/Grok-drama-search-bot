"""Grok Drama Search Bot process: Telegram client and Render health server."""
import asyncio
import logging
import os
import signal
from aiohttp import web
from pyrogram import Client, ContinuePropagation, StopPropagation as _StopUpdate
from config import load_config
from database.mongodb import initialize_mongodb, close_mongodb
from plugins import start, search, channel_index, admin, admin_panel, requests, history_scanner, premium, referral, update_logger
from database.mongodb import MongoStore
from database.premium import notify_expired_subscriptions
from helpers.command_menu import install_command_menu
from helpers.auto_delete import deletion_worker, install_ephemeral_message_deletion
from helpers.button_styles import install_button_styles
from helpers.maintenance import get_maintenance_message, is_maintenance_on
from helpers.peers import ensure_peer
from helpers.permissions import is_admin as has_admin_access

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("grokdrama")
store = MongoStore()


async def warm_up_peers(client):
    """Resolve configured channels once so restart peer-cache misses vanish.

    Force-sub and database channels come from MongoDB; the log channel
    comes from env config. Failures are logged and ignored — the lazy
    warm-up retry in helpers.peers still covers any peer missed here.
    Public usernames stored on each channel record are tried first: a bare
    numeric ID with an empty cache resolves via channels.GetChannels with
    access_hash=0, which Telegram rejects for channels it will not return
    that way, while username resolution succeeds and caches a valid peer.
    """
    targets = []  # (chat_id, username-or-None)
    try:
        force_sub = await store.get("force_sub_channels") or {}
        if isinstance(force_sub, dict):
            for cid, record in force_sub.items():
                username = record.get("username") if isinstance(record, dict) else None
                targets.append((cid, username))
        database = await store.get("database_channels") or {}
        if isinstance(database, dict):
            for cid, record in database.items():
                username = record.get("username") if isinstance(record, dict) else None
                targets.append((cid, username))
        log_channel = await store.get("settings/log_channel_id")
        if log_channel:
            targets.append((log_channel, None))
    except Exception as exc:
        log.warning("Peer warm-up lookup failed (%s)", type(exc).__name__)
        return
    warmed = 0
    seen = set()
    for target, username in targets:
        key = str(target).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            chat_id = int(key) if key.lstrip("-").isdigit() else key
            await ensure_peer(client, chat_id, username=username)
            warmed += 1
        except Exception as exc:
            log.warning("Peer warm-up skipped for %s (%s)", target, type(exc).__name__)
    if warmed:
        log.info("Warmed up %s configured channel peer(s)", warmed)


async def main():
    cfg = load_config()
    initialize_mongodb(cfg.mongodb_uri, cfg.database_name)
    app = Client("grok-drama-search-bot", api_id=cfg.api_id, api_hash=cfg.api_hash, bot_token=cfg.bot_token)
    admin_chat_ids = set(cfg.admin_ids) | {cfg.owner_id}
    if cfg.log_channel_id is not None:
        admin_chat_ids.add(cfg.log_channel_id)
    # delay_seconds=None reads the admin-set value (Bot settings) on every
    # message, so changing it takes effect without a restart.
    install_ephemeral_message_deletion(app, delay_seconds=None, exclude_chat_ids=admin_chat_ids)
    install_button_styles(app, cfg.bot_token)

    async def _is_admin_user(user_id):
        try:
            return await has_admin_access(user_id, cfg.owner_id, cfg.admin_ids)
        except Exception:
            return user_id == cfg.owner_id or user_id in cfg.admin_ids

    # Maintenance gate runs before every other handler. Pyrogram stops at the
    # first matching handler in a group, so this must live in its own earlier
    # group (-5). Admins pass through; everyone else gets the notice only.
    # Channel posts have no from_user and are not user interactions: they must
    # always reach the database-channel indexer (group -3), even while
    # maintenance is on, otherwise files posted during maintenance would be
    # saved nowhere and search would report them missing.
    @app.on_message(group=-5)
    async def maintenance_message_gate(_, message):
        if not await is_maintenance_on():
            return
        chat_type = str(getattr(getattr(message, "chat", None), "type", "")).lower().rsplit(".", 1)[-1]
        if chat_type == "channel":
            return
        sender = getattr(message, "from_user", None)
        if sender is not None and await _is_admin_user(sender.id):
            return
        notice = await get_maintenance_message()
        try:
            await message.reply_text(notice)
        except Exception:
            pass
        raise _StopUpdate

    @app.on_callback_query(group=-5)
    async def maintenance_callback_gate(_, query):
        if not await is_maintenance_on():
            return
        if await _is_admin_user(query.from_user.id):
            return
        notice = await get_maintenance_message()
        try:
            await query.answer(notice, show_alert=True)
        except Exception:
            pass
        raise _StopUpdate

    @app.on_message(group=-1)
    async def preserve_admin_message_chats(_, message):
        sender = getattr(message, "from_user", None)
        chat = getattr(message, "chat", None)
        if sender and chat and int(sender.id) in admin_chat_ids:
            app._ephemeral_message_excluded_chat_ids.add(int(chat.id))
        # Observer only: never shadow the real handlers in this group
        # (for example the add-channel reply handler in plugins/admin.py).
        raise ContinuePropagation

    @app.on_callback_query(group=-1)
    async def preserve_admin_callback_chats(_, query):
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        if int(query.from_user.id) in admin_chat_ids and chat:
            app._ephemeral_message_excluded_chat_ids.add(int(chat.id))
        raise ContinuePropagation

    start.register(app)
    search.register(app)
    channel_index.register(app)
    admin.register(app, cfg)
    admin_panel.register(app, cfg)
    requests.register(app, cfg)
    history_scanner.register(app, cfg)
    premium.register(app, cfg)
    referral.register(app, cfg)
    update_logger.register(app)

    state = {"telegram_ready": False, "started_at": None}
    webapp = web.Application()

    async def health(_):
        return web.json_response({"status": "ok", "telegram_connected": state["telegram_ready"]})

    async def homepage(_):
        return web.Response(text="<!doctype html><html><head><meta charset='utf-8'><title>Grok Drama Search Bot</title></head><body><h1>Grok Drama Search Bot</h1></body></html>", content_type="text/html")

    async def ready(_):
        if not state["telegram_ready"]:
            return web.json_response({"status": "not_ready", "telegram_connected": False}, status=503)
        try:
            await store.get("system_status/health_probe")
        except Exception:
            return web.json_response({"status": "not_ready", "mongodb_connected": False}, status=503)
        return web.json_response({"status": "ready", "telegram_connected": True, "mongodb_connected": True})

    webapp.router.add_get("/", homepage)
    webapp.router.add_get("/health", health)
    webapp.router.add_get("/ready", ready)
    runner = web.AppRunner(webapp, shutdown_timeout=10)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", cfg.port)
    await site.start()
    log.info("Health server listening on port %s", cfg.port)

    stop = asyncio.Event()
    expiry_task = None
    deletion_task = None
    indexing_retry_task = None
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    try:
        await app.start()
        # Warm peers BEFORE the command menu: BotCommandScopeChatMember
        # scopes resolve each admin user as an InputPeer, which fails with
        # PeerIdInvalid on an empty post-restart cache. Warming channels
        # (and, inside install_command_menu, each admin user) first avoids it.
        try:
            await warm_up_peers(app)
        except Exception as exc:
            log.warning("Peer warm-up failed (%s)", type(exc).__name__)
        try:
            await install_command_menu(app, cfg)
            log.info("Telegram command menus updated")
        except Exception as exc:
            log.error("Telegram command menu update failed (%s)", type(exc).__name__)
        state["telegram_ready"] = True
        from datetime import datetime, timezone
        state["started_at"] = datetime.now(timezone.utc).isoformat()
        log.info("Telegram bot started")
        from helpers.log_channel import send_log
        await send_log(app, "Bot process started and Telegram connection is ready.")
        async def expiry_monitor():
            while not stop.is_set():
                try:
                    sent = await notify_expired_subscriptions(app)
                    if sent:
                        log.info("Sent %s premium expiry notifications", sent)
                except Exception as exc:
                    log.warning("Premium expiry check failed (%s)", type(exc).__name__)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=3600)
                except asyncio.TimeoutError:
                    pass
        expiry_task = asyncio.create_task(expiry_monitor(), name="premium-expiry-monitor")
        deletion_task = asyncio.create_task(deletion_worker(app, stop), name="scheduled-message-deletions")
        from plugins.channel_index import retry_failed_indexing
        indexing_retry_task = asyncio.create_task(retry_failed_indexing(app, stop), name="indexing-retry-worker")
        await stop.wait()
    finally:
        state["telegram_ready"] = False
        if expiry_task:
            expiry_task.cancel()
            await asyncio.gather(expiry_task, return_exceptions=True)
        if deletion_task:
            deletion_task.cancel()
            await asyncio.gather(deletion_task, return_exceptions=True)
        if indexing_retry_task:
            indexing_retry_task.cancel()
            await asyncio.gather(indexing_retry_task, return_exceptions=True)
        if app.is_connected:
            from helpers.log_channel import send_log
            await send_log(app, "Bot process is shutting down.")
            await app.stop()
        await runner.cleanup()
        close_mongodb()
        log.info("Bot stopped gracefully")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
