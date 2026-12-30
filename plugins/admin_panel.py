"""Inline admin workflows for plan grants, pricing, tier limits, users and stats."""
from datetime import datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
import time
import uuid
import hashlib
import os

try:
    import psutil
except ImportError:  # Keep the admin panel usable if psutil is not installed.
    psutil = None

_PROCESS_STARTED_AT = time.monotonic()

from pyrogram import StopPropagation, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from database.mongodb import MongoStore
from database import files as indexed_files
from helpers.permissions import is_admin as has_admin_access
from helpers.search import rank
from helpers.auto_delete import parse_delete_after
from helpers.maintenance import get_maintenance_message, is_maintenance_on, set_maintenance

store = MongoStore()
INPUTS = {}
DRAFTS = {}
DB_DELETE_SELECTIONS = {}
DB_DELETE_ATTEMPTS = {}
DELETE_PASSWORD_SHA256 = "16e7038a905a31b61df4cade1b0c207cf55a566bc827d465a9301023b486f8d2"

PLANS = {
    "free": ("FREE", "free"),
    "pro": ("PRO", "pro"),
    "pro_max": ("ULTRA", "pro_max"),
}


def _kb(rows):
    return InlineKeyboardMarkup(rows)


def format_duration(seconds):
    """Human label for a duration in seconds (0/None means off)."""
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        return "Off"
    if seconds <= 0:
        return "Off"
    if seconds % 86400 == 0:
        amount = seconds // 86400
        return f"{amount}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _home_buttons():
    return _kb([
        [InlineKeyboardButton("Premium", callback_data="adm:premium")],
        [InlineKeyboardButton("Database channels", callback_data="adm:channels")],
        [InlineKeyboardButton("Database settings", callback_data="adm:db_settings")],
        [InlineKeyboardButton("Bot settings", callback_data="adm:bot_settings")],
        [InlineKeyboardButton("Log channel", callback_data="adm:log_channel")],
        [InlineKeyboardButton("Force-subscribe channels", callback_data="adm:force_sub")],
        [InlineKeyboardButton("Server status", callback_data="adm:status")],
        [InlineKeyboardButton("Close", callback_data="adm:close")],
    ])


def _back_home():
    return _kb([[InlineKeyboardButton("Back to admin panel", callback_data="adm:home")]])


def _premium_buttons():
    return _kb([
        [InlineKeyboardButton("Active plan", callback_data="adm:assign")],
        [InlineKeyboardButton("Edit premium price", callback_data="adm:prices")],
        [InlineKeyboardButton("Edit limit", callback_data="adm:limits")],
        [InlineKeyboardButton("Premium users", callback_data="adm:premium_users")],
        [InlineKeyboardButton("Back", callback_data="adm:home")],
    ])


def _plan_rows(action):
    return _kb([
        [InlineKeyboardButton("PRO", callback_data=f"adm:{action}:pro")],
        [InlineKeyboardButton("ULTRA", callback_data=f"adm:{action}:pro_max")],
        [InlineKeyboardButton("Back", callback_data="adm:premium")],
    ])


def _limit_plan_rows():
    return _kb([
        [InlineKeyboardButton("FREE", callback_data="adm:limits_plan:free")],
        [InlineKeyboardButton("PRO", callback_data="adm:limits_plan:pro")],
        [InlineKeyboardButton("ULTRA", callback_data="adm:limits_plan:pro_max")],
        [InlineKeyboardButton("Back", callback_data="adm:premium")],
    ])


def parse_limit(text):
    value = str(text).strip().casefold()
    if value in {"unlimited", "none", "no limit"}:
        return "unlimited"
    if not re.fullmatch(r"\d{1,8}", value):
        raise ValueError("Enter a whole number (0 means disabled) or type unlimited.")
    return int(value)


def parse_price(text):
    try:
        amount = Decimal(str(text).strip().replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError("Enter a valid INR amount, for example 499.") from exc
    if not amount.is_finite() or amount < 0 or amount > Decimal("100000000"):
        raise ValueError("Price must be between ₹0 and ₹100,000,000.")
    return int(amount) if amount == amount.to_integral_value() else float(amount)


def _parse_message_delete(value):
    """Parse a bot-message delete duration: 30s, 5m, 2h, 1d or off."""
    text = str(value).strip().casefold()
    if text in {"off", "disabled", "none", "0"}:
        return None
    match = re.fullmatch(r"([1-9]\d{0,4})\s*([smhd])", text)
    if not match:
        raise ValueError("Use a duration such as 30s, 5m, 2h, 1d, or off (for example: msg 30s).")
    seconds = int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if seconds > 48 * 60 * 60:
        raise ValueError("The maximum automatic-delete duration is 48 hours.")
    return seconds


def register(app, cfg):
    async def is_admin(uid):
        return await has_admin_access(uid, cfg.owner_id, cfg.admin_ids)

    async def deny(query):
        await query.answer("Not authorized", show_alert=True)

    @app.on_callback_query(filters.regex(r"^adm:admins$"))
    async def admin_registry_view(_, query):
        if query.from_user.id != cfg.owner_id:
            return await deny(query)
        from database.admins import list_admins
        admins = sorted(set(await list_admins()) | set(cfg.admin_ids) | {cfg.owner_id})
        body = "\n".join(f"• {admin_id}" + (" — Owner" if admin_id == cfg.owner_id else " — Render ADMIN_IDS" if admin_id in cfg.admin_ids else " — MongoDB admin") for admin_id in admins)
        text = "Admin management (Owner only)\n\n" + body + "\n\nAdd: /admin_add USER_ID\nRemove: /admin_remove USER_ID\nList: /admin_list"
        await query.message.edit_text(text, reply_markup=_kb([[InlineKeyboardButton("Back", callback_data="adm:home")]]))
        await query.answer()

    @app.on_message(filters.command([
        "admin_status", "admin_indexing", "admin_channels", "admin_addchannel",
        "admin_channel_enable", "admin_channel_disable", "admin_channel_remove",
        "admin_db_settings", "admin_db_clear", "admin_db_delete", "admin_bot_settings",
        "admin_auto_delete", "admin_log_channel", "admin_log_set", "admin_log_remove",
        "admin_force_sub", "admin_force_add", "admin_force_remove", "admin_premium",
        "admin_activate", "admin_prices", "admin_set_price", "admin_limits",
        "admin_set_limit", "admin_premium_users", "admin_set_expiry", "admin_filters",
        "admin_filter_add", "admin_filter_remove", "admin_cancel",
        "admin_maintenance", "admin_maintenance_on", "admin_maintenance_off",
        "admin_add", "admin_remove", "admin_list", "admin_health", "admin_retry_index",
    ]))
    async def admin_commands(_, message):
        if not message.from_user or not await is_admin(message.from_user.id):
            return
        args = list(getattr(message, "command", []))[1:]
        command = (getattr(message, "command", [""])[0] or "").split("@", 1)[0].lower()
        uid = message.from_user.id

        def usage(text):
            return message.reply_text("Usage: " + text)

        if command in {"admin_add", "admin_remove", "admin_list"}:
            if uid != cfg.owner_id:
                return await message.reply_text("Owner only. Admin management is restricted to the bot owner.")
            from database.admins import add_admin, remove_admin, list_admins
            if command == "admin_list":
                admins = sorted(set(await list_admins()) | set(cfg.admin_ids) | {cfg.owner_id})
                body = "\n".join(f"• {admin_id}" + (" — Owner" if admin_id == cfg.owner_id else " — Render ADMIN_IDS" if admin_id in cfg.admin_ids else " — MongoDB admin") for admin_id in admins)
                return await message.reply_text("Registered admins:\n" + body)
            if len(args) != 1 or not args[0].isdigit() or int(args[0]) <= 0:
                return await usage(f"/{command} <telegram_user_id>")
            target = int(args[0])
            if target == cfg.owner_id:
                return await message.reply_text("The owner is already the highest-level administrator.")
            if command == "admin_add":
                if target in cfg.admin_ids:
                    return await message.reply_text("That user is already configured in Render ADMIN_IDS.")
                await add_admin(target, uid)
                action_text = f"Admin {target} added. Ask them to open the bot and send /start so their private admin command menu can be installed."
            else:
                if target in cfg.admin_ids:
                    return await message.reply_text("This admin ID is configured in Render ADMIN_IDS. Remove it from Render Environment and redeploy to revoke access.")
                await remove_admin(target, cfg.owner_id)
                try:
                    from pyrogram.types import BotCommandScopeChatMember
                    await app.delete_bot_commands(scope=BotCommandScopeChatMember(chat_id=target, user_id=target))
                except Exception:
                    pass
                action_text = f"Admin {target} removed. Their admin permissions have been revoked."
            try:
                from helpers.command_menu import install_command_menu
                await install_command_menu(app, cfg)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("Command menu refresh failed after admin change (%s)", type(exc).__name__)
            await store.push("activity_logs", {"admin_id": uid, "action": command, "target": str(target), "result": "success", "timestamp": datetime.now(timezone.utc).isoformat()})
            return await message.reply_text(action_text)

        if command == "admin_health":
            from helpers.monitoring import snapshot
            from database.mongodb import _db
            import asyncio
            metrics = await asyncio.to_thread(snapshot)
            try:
                await asyncio.to_thread(_db().command, "ping")
                database_state = "Connected"
            except Exception as exc:
                database_state = f"Unavailable ({type(exc).__name__})"
            lines = ["Server health", f"CPU: {metrics.get('cpu_percent') if metrics.get('cpu_percent') is not None else 'n/a'}%", f"Process RAM: {metrics.get('process_rss') or 'n/a'}", f"System RAM: {metrics.get('memory_available') or 'n/a'} available / {metrics.get('memory_total') or 'n/a'}", f"Load average (1m): {metrics.get('system_load_1m') if metrics.get('system_load_1m') is not None else 'n/a'}", f"Uptime: {metrics.get('uptime_seconds', 0)} seconds", f"MongoDB: {database_state}"]
            return await message.reply_text("\n".join(lines))

        if command == "admin_status":
            users = await store.get("users") or {}
            files = await store.get("files") or {}
            searches = await store.get("search_history") or {}
            deliveries = await store.get("usage_stats/user_deliveries") or {}
            blocked = sum(1 for value in users.values() if isinstance(value, dict) and value.get("status") == "blocked") if isinstance(users, dict) else 0
            search_count = sum(len(value) for value in searches.values() if isinstance(value, dict)) if isinstance(searches, dict) else 0
            delivery_count = sum(len(value) for value in deliveries.values() if isinstance(value, dict)) if isinstance(deliveries, dict) else 0
            return await message.reply_text(f"Bot status\nUsers: {len(users) if isinstance(users, dict) else 0}\nBlocked users: {blocked}\nFiles: {len(files) if isinstance(files, dict) else 0}\nSearches: {search_count}\nDeliveries: {delivery_count}")

        if command == "admin_retry_index":
            queue = await store.get("index_retry_queue") or {}
            if not isinstance(queue, dict) or not queue:
                return await message.reply_text("There are no failed indexing jobs waiting for retry.")
            from datetime import timedelta
            now = datetime.now(timezone.utc).isoformat()
            for key, item in queue.items():
                if isinstance(item, dict) and item.get("status") == "failed":
                    await store.update(f"index_retry_queue/{key}", {"status": "pending", "attempts": 0, "next_attempt_at": now, "last_error": None})
            return await message.reply_text(f"Index retry queue checked. Pending jobs: {len(queue)}. The background worker will retry a small batch automatically.")

        if command == "admin_indexing":
            files = await store.get("usage_stats/indexing") or {}
            from database.channels import list_channels
            channels = await list_channels()
            retry_queue = await store.get("index_retry_queue") or {}
            retry_count = sum(1 for item in retry_queue.values() if isinstance(item, dict)) if isinstance(retry_queue, dict) else 0
            return await message.reply_text(f"Indexing dashboard\nActive channels: {sum(bool(v.get('enabled', True)) for v in channels.values())}\nIndexed: {files.get('indexed', '—')}\nPending review: {files.get('pending', '—')}\nFailed: {files.get('failed', '—')}\nRetry queue: {retry_count}\nLast indexed: {files.get('last_indexed_at', '—')}")

        if command in {"admin_channels", "admin_addchannel", "admin_channel_enable", "admin_channel_disable", "admin_channel_remove"}:
            from database.channels import list_channels as get_channels, save_channel as put_channel, remove_channel as delete_channel
            if command == "admin_channels":
                channels = await get_channels()
                text = "\n".join(f"{cid}: {item.get('title', 'Untitled')} — {'enabled' if item.get('enabled', True) else 'disabled'}" for cid, item in channels.items())
                return await message.reply_text(text or "No database channels configured.")
            if command == "admin_addchannel":
                if len(args) != 1:
                    return await usage("/admin_addchannel <channel_id_or_@username>")
                try:
                    chat = await app.get_chat(args[0])
                    member = await app.get_chat_member(chat.id, "me")
                    role = str(getattr(member.status, "value", member.status)).lower().rsplit(".", 1)[-1]
                    if role not in {"administrator", "owner", "creator"}:
                        return await message.reply_text("Add the bot as a channel administrator first.")
                    await put_channel(chat.id, chat.title or str(chat.id), chat.username, True)
                    await store.update("channel_indexing/" + str(chat.id), {"enabled": True, "last_configured_at": datetime.now(timezone.utc).isoformat()})
                    return await message.reply_text(f"Database channel added: {chat.title} ({chat.id}).")
                except Exception:
                    return await message.reply_text("Could not verify that channel; check the ID/username and bot admin permissions.")
            if len(args) != 1 or not args[0].lstrip("-").isdigit():
                return await usage(f"/{command} <channel_id>")
            cid = str(int(args[0]))
            channels = await get_channels()
            current = channels.get(cid)
            if not current:
                return await message.reply_text("Channel is not configured.")
            if command == "admin_channel_remove":
                await delete_channel(cid)
                return await message.reply_text(f"Removed {current.get('title', cid)}; indexed file records were retained.")
            enabled = command == "admin_channel_enable"
            await put_channel(int(cid), current.get("title", cid), current.get("username"), enabled)
            return await message.reply_text(f"{current.get('title', cid)} is now {'enabled' if enabled else 'disabled'}.")

        if command == "admin_db_settings":
            return await message.reply_text("Database commands:\n/admin_db_clear — clear all indexed file records (password required)\n/admin_db_delete <words> — search files, then select a record to delete (password required).")
        if command == "admin_db_clear":
            INPUTS[uid] = {"kind": "db_clear_all_password", "created": time.monotonic()}
            return await message.reply_text("This permanently deletes all indexed file records and indexes. Send the deletion password in this private chat, or /admin_cancel. Do not share it in a group.")
        if command == "admin_db_delete":
            query = " ".join(args).strip()
            if not query or len(query) > 120:
                return await usage("/admin_db_delete <search words>")
            INPUTS[uid] = {"kind": "db_search_files", "created": time.monotonic()}
            return await message.reply_text(f"Now send this search text to find records for deletion: {query}")

        if command == "admin_bot_settings":
            raw = await store.get("settings/auto_delete_seconds")
            try: seconds = 60 if raw in (None, "") else int(raw or 0)
            except (TypeError, ValueError): seconds = 0
            message_seconds = await store.get("settings/message_delete_seconds")
            try: message_seconds = 10 if message_seconds in (None, "") else int(message_seconds or 0)
            except (TypeError, ValueError): message_seconds = 10
            maintenance = "ON" if await is_maintenance_on() else "OFF"
            return await message.reply_text(
                f"Automatic file deletion: {'Off' if seconds <= 0 else str(seconds) + ' seconds'}\n"
                f"Bot message auto-delete: {format_duration(message_seconds)} (all other bot messages)\n"
                f"Maintenance mode: {maintenance}\n"
                "Set with /admin_auto_delete 30m, 2h, 1d, or off.\n"
                "Maintenance: /admin_maintenance_on or /admin_maintenance_off."
            )
        if command == "admin_auto_delete":
            if len(args) != 1:
                return await usage("/admin_auto_delete <duration|off>")
            try: seconds = parse_delete_after(args[0])
            except ValueError as exc: return await message.reply_text(str(exc))
            await store.set("settings/auto_delete_seconds", seconds or 0)
            return await message.reply_text("Automatic file deletion turned off." if not seconds else f"Automatic file deletion set to {args[0]} ({seconds} seconds).")
        if command == "admin_maintenance":
            on = await is_maintenance_on()
            return await message.reply_text(
                f"Maintenance mode is {'ON' if on else 'OFF'}.\n"
                "Turn it on with /admin_maintenance_on, off with /admin_maintenance_off. "
                "Admins can still use the bot while it is on.",
                reply_markup=_kb([
                    [InlineKeyboardButton("Maintenance ON", callback_data="adm:maint_on")],
                    [InlineKeyboardButton("Maintenance OFF", callback_data="adm:maint_off")],
                ]),
            )
        if command == "admin_maintenance_on":
            await set_maintenance(True)
            return await message.reply_text("Maintenance mode turned ON. Non-admin users will only see the maintenance notice.")
        if command == "admin_maintenance_off":
            await set_maintenance(False)
            return await message.reply_text("Maintenance mode turned OFF. The bot is back to normal.")

        if command == "admin_log_channel":
            channel_id = await store.get("settings/log_channel_id")
            title = await store.get("settings/log_channel_title")
            return await message.reply_text(f"Log Channel: {title or channel_id} ({channel_id})" if channel_id else "No Log Channel configured. Set one with /admin_log_set <channel_id_or_@username>.")
        if command == "admin_log_set":
            if len(args) != 1: return await usage("/admin_log_set <channel_id_or_@username>")
            try:
                ref = int(args[0]) if re.fullmatch(r"-?\d+", args[0]) else args[0] if args[0].startswith("@") else "@" + args[0]
                chat = await app.get_chat(ref)
                member = await app.get_chat_member(chat.id, "me")
                role = str(getattr(member.status, "value", member.status)).lower().rsplit(".", 1)[-1]
                if role not in {"administrator", "owner", "creator"}:
                    return await message.reply_text("The bot must be a channel administrator with permission to post.")
                await app.send_message(chat.id, "Log channel connected. Bot events will be sent here.")
                await store.set("settings/log_channel_id", int(chat.id))
                await store.set("settings/log_channel_title", getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id))
                return await message.reply_text(f"Log Channel configured: {chat.title} ({chat.id}).")
            except Exception:
                return await message.reply_text("Could not set Log Channel. Check the ID/username and bot posting permission.")
        if command == "admin_log_remove":
            await store.delete("settings/log_channel_id")
            await store.delete("settings/log_channel_title")
            return await message.reply_text("Log Channel removed.")

        if command == "admin_force_sub":
            from database.force_sub import list_force_sub_channels
            channels = await list_force_sub_channels()
            text = "\n".join(f"{cid}: {value.get('title', cid)}" for cid, value in channels.items())
            return await message.reply_text(text or "No force-subscribe channels configured.")
        if command == "admin_force_add":
            if len(args) not in (1, 2): return await usage("/admin_force_add <channel_id_or_@username> [telegram_join_url]")
            from database.force_sub import force_sub_chat_reference, parse_force_sub_input, save_force_sub_channel
            try:
                ref, invite_link = parse_force_sub_input(" ".join(args))
                chat_ref = force_sub_chat_reference(ref)
                chat = await app.get_chat(chat_ref)
                member = await app.get_chat_member(chat.id, "me")
                role = str(getattr(member.status, "value", member.status)).lower().rsplit(".", 1)[-1]
                if role not in {"administrator", "owner", "creator"}:
                    return await message.reply_text("Add the bot as an administrator in that channel first.")
                await save_force_sub_channel(chat.id, chat.title or str(chat.id), chat.username, invite_link or getattr(chat, "invite_link", None))
                return await message.reply_text(f"Force-subscribe channel added: {chat.title} ({chat.id}).")
            except ValueError as exc:
                return await message.reply_text(str(exc))
            except Exception:
                return await message.reply_text("Could not verify channel. Check the channel ID/username and ensure the bot is an administrator.")
        if command == "admin_force_remove":
            if len(args) != 1 or not args[0].lstrip("-").isdigit(): return await usage("/admin_force_remove <channel_id>")
            from database.force_sub import remove_force_sub_channel
            await remove_force_sub_channel(args[0])
            return await message.reply_text("Force-subscribe channel removed.")

        if command == "admin_premium":
            return await message.reply_text("Premium commands:\n/admin_activate <pro|ultra> <user_id> <days>\n/admin_prices\n/admin_set_price <pro|ultra> <amount>\n/admin_limits\n/admin_set_limit <free|pro|ultra> <daily|send_all> <number|unlimited>\n/admin_premium_users\n/admin_set_expiry <user_id> <YYYY-MM-DD>")
        if command == "admin_activate":
            if len(args) != 3 or args[0].lower() not in {"pro", "pro_max", "ultra"} or not args[1].isdigit() or not args[2].isdigit() or not 1 <= int(args[2]) <= 3650:
                return await usage("/admin_activate <pro|ultra> <user_id> <days>")
            target = args[1]
            if not await store.get(f"users/{target}"):
                return await message.reply_text("That user must start the bot before a plan can be granted.")
            token = uuid.uuid4().hex[:8]
            plan_key = "pro_max" if args[0].lower() == "ultra" else args[0].lower()
            plan = PLANS[plan_key][0]
            DRAFTS[(uid, token)] = {"kind": "activate", "plan": plan, "target": target, "days": int(args[2])}
            return await message.reply_text(f"Confirm {plan} for user {target} for {args[2]} days?", reply_markup=_kb([[InlineKeyboardButton("Yes, activate", callback_data=f"adm:save:activate:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:activate:{token}")]]))
        if command == "admin_prices":
            settings = await store.get("settings") or {}
            return await message.reply_text(f"Premium prices (INR)\nPRO: ₹{settings.get('pro_price_inr', 'not set')}\nULTRA: ₹{settings.get('pro_max_price_inr', 'not set')}\nUse /admin_set_price <pro|ultra> <amount>.")
        if command == "admin_set_price":
            if len(args) != 2 or args[0].lower() not in {"pro", "pro_max", "ultra"}: return await usage("/admin_set_price <pro|ultra> <amount>")
            try: value = parse_price(args[1])
            except ValueError as exc: return await message.reply_text(str(exc))
            key = "pro_max" if args[0].lower() == "ultra" else args[0].lower(); token = uuid.uuid4().hex[:8]; label = PLANS[key][0]
            DRAFTS[(uid, token)] = {"kind": "price", "setting": f"{key}_price_inr", "value": value, "label": label}
            return await message.reply_text(f"Confirm {label} price ₹{value}?", reply_markup=_kb([[InlineKeyboardButton("Save", callback_data=f"adm:save:price:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:price:{token}")]]))
        if command == "admin_limits":
            settings = await store.get("settings") or {}
            lines = ["Configured limits (default values shown if not set):"]
            for key, (label, _) in PLANS.items():
                lines.append(f"{label}: daily={settings.get(f'{key}_limit', 'default')} · send_all={settings.get(f'{key}_send_all_limit', 'default')}")
            lines.append("Set with /admin_set_limit <free|pro|ultra> <daily|send_all> <number|unlimited>")
            return await message.reply_text("\n".join(lines))
        if command == "admin_set_limit":
            if len(args) != 3 or args[0].lower() not in {"free", "pro", "pro_max", "ultra"} or args[1].lower() not in {"daily", "send_all"}:
                return await usage("/admin_set_limit <free|pro|ultra> <daily|send_all> <number|unlimited>")
            try: value = parse_limit(args[2])
            except ValueError as exc: return await message.reply_text(str(exc))
            key = "pro_max" if args[0].lower() == "ultra" else args[0].lower(); kind = args[1].lower(); token = uuid.uuid4().hex[:8]
            setting = f"{key}_limit" if kind == "daily" else f"{key}_send_all_limit"
            label = f"{PLANS[key][0]} {kind}"
            DRAFTS[(uid, token)] = {"kind": "limit", "setting": setting, "value": value, "label": label}
            return await message.reply_text(f"Confirm {label} limit: {value}?", reply_markup=_kb([[InlineKeyboardButton("Save", callback_data=f"adm:save:limit:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:limit:{token}")]]))
        if command == "admin_premium_users":
            records = await store.get("premium_users") or {}; users = await store.get("users") or {}
            lines = []
            if isinstance(records, dict):
                for user_id, item in records.items():
                    if isinstance(item, dict) and item.get("status") == "active":
                        profile = users.get(str(user_id), {}) if isinstance(users, dict) else {}
                        name = " ".join(x for x in (profile.get("first_name"), profile.get("last_name")) if x).strip() or profile.get("username") or "—"
                        lines.append(f"{name} · {item.get('plan', 'PRO')} · ID {user_id} · expires {item.get('expires_at', '—')}")
            return await message.reply_text("\n".join(lines[:50]) or "No active premium users.")
        if command == "admin_set_expiry":
            if len(args) != 2 or not args[0].isdigit(): return await usage("/admin_set_expiry <user_id> <YYYY-MM-DD>")
            try:
                day = datetime.strptime(args[1], "%Y-%m-%d").date()
                expiry = datetime.combine(day, datetime_time.max, tzinfo=timezone.utc).isoformat()
                if datetime.fromisoformat(expiry) <= datetime.now(timezone.utc): raise ValueError
            except ValueError:
                return await message.reply_text("Enter a future date in YYYY-MM-DD format.")
            token = uuid.uuid4().hex[:8]
            DRAFTS[(uid, token)] = {"kind": "expiry", "target": args[0], "expires_at": expiry}
            return await message.reply_text(f"Confirm expiry change for {args[0]} to {expiry}?", reply_markup=_kb([[InlineKeyboardButton("Update", callback_data=f"adm:save:expiry:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:expiry:{token}")]]))

        if command == "admin_filters":
            configured = await store.get("settings/text_filters") or {}
            items = list(configured.items()) if isinstance(configured, dict) else list(enumerate(configured)) if isinstance(configured, (list, tuple)) else []
            return await message.reply_text("\n".join(f"{key}: {value}" for key, value in items) or "No text filters configured.")
        if command == "admin_filter_add":
            phrase = (getattr(message, "text", "").split(None, 1)[1] if len(getattr(message, "text", "").split(None, 1)) > 1 else "").strip()
            if not phrase or len(phrase) > 100: return await usage("/admin_filter_add <phrase up to 100 characters>")
            token = uuid.uuid4().hex[:8]
            DRAFTS[(uid, token)] = {"kind": "text_filter", "key": uuid.uuid4().hex[:8], "phrase": phrase}
            return await message.reply_text(f"Confirm filter phrase: {phrase}", reply_markup=_kb([[InlineKeyboardButton("Save", callback_data=f"adm:save:text_filter:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:text_filter:{token}")]]))
        if command == "admin_filter_remove":
            if len(args) != 1: return await usage("/admin_filter_remove <filter_key>")
            key = args[0]
            def remove(current):
                if isinstance(current, dict):
                    current = dict(current); current.pop(key, None); return current
                if isinstance(current, list) and key.isdigit() and int(key) < len(current): return [value for index, value in enumerate(current) if index != int(key)]
                return current
            await store.transaction("settings/text_filters", remove)
            return await message.reply_text(f"Filter {key} removed if it existed.")

        if command == "admin_cancel":
            INPUTS.pop(uid, None)
            for key in [key for key in DRAFTS if key[0] == uid]: DRAFTS.pop(key, None)
            return await message.reply_text("Pending admin input/confirmation cancelled.")

    async def ask_input(query, state, prompt):
        INPUTS[query.from_user.id] = {**state, "created": time.monotonic()}
        await query.message.reply_text(prompt, reply_markup=_kb([
            [InlineKeyboardButton("Cancel", callback_data="adm:cancel_input")]
        ]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:db_settings$"))
    async def database_settings(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await query.message.edit_text("Database settings\nChoose a file cleanup action. These deletions cannot be undone.", reply_markup=_kb([
            [InlineKeyboardButton("Clear all files", callback_data="adm:db_clear_all")],
            [InlineKeyboardButton("Clear selected files", callback_data="adm:db_clear_selected")],
            [InlineKeyboardButton("Back", callback_data="adm:home")],
        ]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:log_channel$"))
    async def log_channel_menu(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        channel_id = await store.get("settings/log_channel_id")
        channel_title = await store.get("settings/log_channel_title")
        current = f"Connected: {channel_title or channel_id} ({channel_id})" if channel_id else "No log channel is configured."
        rows = [[InlineKeyboardButton("Add / change log channel", callback_data="adm:log_channel_add")]]
        if channel_id:
            rows.append([InlineKeyboardButton("Remove log channel", callback_data="adm:log_channel_remove")])
        rows.append([InlineKeyboardButton("Back", callback_data="adm:home")])
        await query.message.edit_text(f"Log channel\n{current}\n\nThe bot must be an administrator with permission to post. New file indexes and history scans are reported here.", reply_markup=_kb(rows))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:log_channel_add$"))
    async def log_channel_add_prompt(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await ask_input(query, {"kind": "log_channel"}, "Send the log channel ID (for example, -1001234567890) or public username (for example, @my_logs). Add the bot as an administrator with permission to post first.")

    @app.on_callback_query(filters.regex(r"^adm:log_channel_remove$"))
    async def log_channel_remove(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await store.delete("settings/log_channel_id")
        await store.delete("settings/log_channel_title")
        INPUTS.pop(query.from_user.id, None)
        await query.message.edit_text("Log channel removed. The bot will no longer send activity logs to a channel.", reply_markup=_kb([
            [InlineKeyboardButton("Configure log channel", callback_data="adm:log_channel")],
            [InlineKeyboardButton("Back to admin panel", callback_data="adm:home")],
        ]))
        await query.answer("Removed")

    @app.on_callback_query(filters.regex(r"^adm:bot_settings$"))
    async def bot_settings(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        seconds = await store.get("settings/auto_delete_seconds")
        try:
            seconds = 60 if seconds in (None, "") else int(seconds or 0)
        except (TypeError, ValueError):
            seconds = 0
        message_seconds = await store.get("settings/message_delete_seconds")
        try:
            message_seconds = 10 if message_seconds in (None, "") else int(message_seconds or 0)
        except (TypeError, ValueError):
            message_seconds = 10
        maintenance_on = await is_maintenance_on()
        text = (
            "Bot settings\n"
            f"Automatic file deletion: {format_duration(seconds)}\n"
            f"Bot message auto-delete: {format_duration(message_seconds)} (all other bot messages)\n"
            f"Maintenance mode: {'ON' if maintenance_on else 'OFF'}\n\n"
            "File auto-delete: tap a button below or send a duration such as 30m, 2h, 1d (max 48h), or off.\n"
            "Message auto-delete: tap a button below or send msg 30s, msg 5m, msg off.\n"
            "Maintenance ON: every non-admin message gets the maintenance notice and nothing else runs. Admins keep full access."
        )
        await query.message.edit_text(text, reply_markup=_kb([
            [InlineKeyboardButton("File delete: 10m", callback_data="adm:fdel:600"),
             InlineKeyboardButton("File delete: 1h", callback_data="adm:fdel:3600")],
            [InlineKeyboardButton("File delete: 2h", callback_data="adm:fdel:7200"),
             InlineKeyboardButton("File delete: Off", callback_data="adm:fdel:0")],
            [InlineKeyboardButton("Msg delete: 10s", callback_data="adm:mdel:10"),
             InlineKeyboardButton("Msg delete: 1m", callback_data="adm:mdel:60")],
            [InlineKeyboardButton("Msg delete: 5m", callback_data="adm:mdel:300"),
             InlineKeyboardButton("Msg delete: Off", callback_data="adm:mdel:0")],
            [InlineKeyboardButton("Maintenance ON", callback_data="adm:maint_on"),
             InlineKeyboardButton("Maintenance OFF", callback_data="adm:maint_off")],
            [InlineKeyboardButton("Back", callback_data="adm:home")],
        ]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:fdel:(0|600|3600|7200)$"))
    async def bot_file_delete_set(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        seconds = int(query.matches[0].group(1))
        await store.set("settings/auto_delete_seconds", seconds)
        INPUTS.pop(query.from_user.id, None)
        label = format_duration(seconds)
        await query.message.edit_text(
            f"Bot settings\nAutomatic file deletion: {label}\nSaved. Tap Bot settings to change it again.",
            reply_markup=_kb([[InlineKeyboardButton("Bot settings", callback_data="adm:bot_settings")],
                              [InlineKeyboardButton("Back", callback_data="adm:home")]]),
        )
        await query.answer("Saved")

    @app.on_callback_query(filters.regex(r"^adm:mdel:(0|10|60|300)$"))
    async def bot_message_delete_set(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        seconds = int(query.matches[0].group(1))
        await store.set("settings/message_delete_seconds", seconds)
        INPUTS.pop(query.from_user.id, None)
        label = format_duration(seconds)
        await query.message.edit_text(
            f"Bot settings\nBot message auto-delete: {label}\nSaved. This applies to all other bot messages from now on.",
            reply_markup=_kb([[InlineKeyboardButton("Bot settings", callback_data="adm:bot_settings")],
                              [InlineKeyboardButton("Back", callback_data="adm:home")]]),
        )
        await query.answer("Saved")

    @app.on_callback_query(filters.regex(r"^adm:maint_(on|off)$"))
    async def maintenance_toggle(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        enabled = query.matches[0].group(1) == "on"
        await set_maintenance(enabled)
        INPUTS.pop(query.from_user.id, None)
        if enabled:
            notice = await get_maintenance_message()
            text = f"Maintenance mode is ON.\n\n{notice}\n\nNon-admin users now only see this notice. Admins keep full access."
        else:
            text = "Maintenance mode is OFF. The bot is back to normal for everyone."
        await query.message.edit_text(text, reply_markup=_kb([
            [InlineKeyboardButton("Bot settings", callback_data="adm:bot_settings")],
            [InlineKeyboardButton("Back", callback_data="adm:home")],
        ]))
        await query.answer("Maintenance ON" if enabled else "Maintenance OFF")

    @app.on_callback_query(filters.regex(r"^adm:bot_delete_off$"))
    async def bot_delete_off(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await store.set("settings/auto_delete_seconds", 0)
        INPUTS.pop(query.from_user.id, None)
        await query.message.edit_text("Bot settings\nAutomatic file deletion is Off.", reply_markup=_kb([[InlineKeyboardButton("Bot settings", callback_data="adm:bot_settings")], [InlineKeyboardButton("Back", callback_data="adm:home")]]))
        await query.answer("Saved")

    @app.on_callback_query(filters.regex(r"^adm:db_clear_all$"))
    async def clear_all_prompt(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        INPUTS[query.from_user.id] = {"kind": "db_clear_all_password", "created": time.monotonic()}
        await query.message.reply_text("This permanently removes all indexed file records and file search indexes. Send the database deletion password in a private chat with the bot to continue, or tap Cancel.", reply_markup=_kb([
            [InlineKeyboardButton("Cancel", callback_data="adm:cancel_input")]
        ]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:db_clear_selected$"))
    async def clear_selected_prompt(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await ask_input(query, {"kind": "db_search_files"}, "Send a file name or words to search across indexed filenames, titles, captions and uploader/source details.")

    @app.on_callback_query(filters.regex(r"^adm:dbsel:([a-f0-9]{8}):(\d{1,2})$"))
    async def selected_file_prompt(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        token, index = query.matches[0].group(1), int(query.matches[0].group(2))
        selected = DB_DELETE_SELECTIONS.get((query.from_user.id, token), [])
        if index >= len(selected): return await query.answer("Search result expired. Search again.", show_alert=True)
        uid, label = selected[index]
        INPUTS[query.from_user.id] = {"kind": "db_delete_selected_password", "target": uid, "label": label, "created": time.monotonic()}
        await query.message.reply_text(f"Delete this file permanently?\n{label}\nSend the database deletion password in a private chat with the bot to confirm.", reply_markup=_kb([
            [InlineKeyboardButton("Cancel", callback_data="adm:cancel_input")]
        ]))
        await query.answer()

    async def _uid_paths(root, target_uid):
        tree = await store.get(root) or {}
        paths = []
        def visit(node, path):
            if not isinstance(node, dict): return
            if target_uid in node:
                paths.append(path + "/" + target_uid)
            for key, value in node.items():
                if isinstance(value, dict): visit(value, path + "/" + str(key))
        visit(tree, root)
        return paths

    async def _delete_file(uid):
        paths = ["files/" + uid, "file_unique_ids/" + uid, "pending_reviews/" + uid]
        paths.extend(await _uid_paths("search_index", uid))
        paths.extend(await _uid_paths("search_tokens", uid))
        await store.update("", {path: None for path in paths})
        indexed_files.invalidate_file_catalog()

    async def _clear_file_database():
        await store.update("", {path: None for path in ("files", "search_index", "search_tokens", "file_unique_ids", "pending_reviews")})
        indexed_files.invalidate_file_catalog()

    @app.on_callback_query(filters.regex(r"^adm:premium$"))
    async def premium_panel(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await query.message.edit_text("Premium management", reply_markup=_premium_buttons())
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:assign$"))
    async def assign_plan_menu(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await query.message.edit_text("Choose the plan to activate", reply_markup=_plan_rows("assign_plan"))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:assign_plan:(pro|pro_max)$"))
    async def choose_assign_plan(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        key = query.matches[0].group(1)
        display, plan_key = PLANS[key]
        INPUTS[query.from_user.id] = {"kind": "assign_user", "plan": display, "created": time.monotonic()}
        await query.message.reply_text(f"Enter the Telegram user ID for the {display} plan.", reply_markup=_kb([
            [InlineKeyboardButton("Cancel", callback_data="adm:cancel_input")]
        ]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:prices$"))
    async def prices_menu(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        prices = await store.get("settings") or {}
        text = ("Edit premium price (INR)\n"
                f"PRO: ₹{prices.get('pro_price_inr', 'not set')}\n"
                f"ULTRA: ₹{prices.get('pro_max_price_inr', 'not set')}")
        await query.message.edit_text(text, reply_markup=_plan_rows("price_plan"))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:price_plan:(pro|pro_max)$"))
    async def select_price_plan(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        key = query.matches[0].group(1)
        label = PLANS[key][0]
        await ask_input(query, {"kind": "price", "plan_key": key, "label": label}, f"Send the new {label} price in Indian rupees (INR).")

    @app.on_callback_query(filters.regex(r"^adm:limits$"))
    async def limits_menu(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        settings = await store.get("settings") or {}
        lines = ["Edit tier limits. Daily = Send actions/day; Send All = batch clicks/day (each batch sends the current page). Type ‘unlimited’ for no cap."]
        for key, (label, _) in PLANS.items():
            daily = settings.get(f"{key}_limit", "unlimited" if key == "pro_max" else "default")
            send_all = settings.get(f"{key}_send_all_limit", "disabled" if key == "free" else "default")
            lines.append(f"{label}: daily {daily} · send-all {send_all}")
        await query.message.edit_text("\n".join(lines), reply_markup=_limit_plan_rows())
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:limits_plan:(free|pro|pro_max)$"))
    async def choose_limits_plan(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        key = query.matches[0].group(1)
        label = PLANS[key][0]
        await query.message.edit_text(f"Choose which {label} limit to edit", reply_markup=_kb([
            [InlineKeyboardButton("Daily file limit", callback_data=f"adm:limit_kind:daily:{key}")],
            [InlineKeyboardButton("Send All batches/day", callback_data=f"adm:limit_kind:send_all:{key}")],
            [InlineKeyboardButton("Back", callback_data="adm:limits")],
        ]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:limit_kind:(daily|send_all):(free|pro|pro_max)$"))
    async def set_limit_prompt(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        kind, key = query.matches[0].group(1), query.matches[0].group(2)
        label = PLANS[key][0]
        field = "daily file delivery actions" if kind == "daily" else "Send All batch clicks per day"
        await ask_input(query, {"kind": "limit", "plan_key": key, "limit_kind": kind},
                        f"Send the {label} {field} limit as a whole number; 0 disables it, or type unlimited.")

    @app.on_callback_query(filters.regex(r"^adm:premium_users$"))
    async def premium_users(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        entitlements = await store.get("premium_users") or {}
        profiles = await store.get("users") or {}
        rows = []
        if isinstance(entitlements, dict):
            for uid, record in sorted(entitlements.items(), key=lambda item: str(item[1].get("expires_at", "")) if isinstance(item[1], dict) else ""):
                if not isinstance(record, dict) or record.get("status") != "active": continue
                user = profiles.get(str(uid), {}) if isinstance(profiles, dict) else {}
                name = " ".join(part for part in [user.get("first_name"), user.get("last_name")] if part).strip()
                if not name: name = ("@" + user["username"]) if user.get("username") else str(uid)
                rows.append([InlineKeyboardButton(f"{name[:32]} · {record.get('plan', 'PRO')}", callback_data=f"adm:puser:{uid}")])
        rows = rows[:40]
        rows.append([InlineKeyboardButton("Back", callback_data="adm:premium")])
        await query.message.edit_text("Premium users" if len(rows) > 1 else "No active premium users found.", reply_markup=_kb(rows))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:puser:(\d{1,20})$"))
    async def premium_user_detail(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        uid = query.matches[0].group(1)
        entry = await store.get(f"premium_users/{uid}") or {}
        profile = await store.get(f"users/{uid}") or {}
        name = " ".join(part for part in [profile.get("first_name"), profile.get("last_name")] if part).strip() or profile.get("username") or uid
        text = f"{name}\nID: {uid}\nPlan: {entry.get('plan', 'PRO')}\nExpiry: {entry.get('expires_at', '—')}"
        await query.message.edit_text(text, reply_markup=_kb([
            [InlineKeyboardButton("Edit expiry date", callback_data=f"adm:expiry_edit:{uid}")],
            [InlineKeyboardButton("Back to premium users", callback_data="adm:premium_users")],
        ]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:expiry_edit:(\d{1,20})$"))
    async def edit_expiry_prompt(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        uid = query.matches[0].group(1)
        await ask_input(query, {"kind": "expiry", "target": uid}, "Send the new expiry date as YYYY-MM-DD (UTC).")

    @app.on_callback_query(filters.regex(r"^adm:status$"))
    async def stats(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await query.answer("Checking server status…")

        users = await store.get("users") or {}
        groups = await store.get("groups") or {}
        files = await store.get("files") or {}
        dramas = await store.get("dramas") or {}
        searches = await store.get("search_history") or {}
        deliveries = await store.get("usage_stats/user_deliveries") or {}

        def count(value):
            return len(value) if isinstance(value, (dict, list, tuple, set)) else 0

        user_count = count(users)
        group_count = count(groups)
        file_count = count(files)
        drama_count = count(dramas)
        blocked = sum(1 for value in users.values() if isinstance(value, dict) and value.get("status") == "blocked") if isinstance(users, dict) else 0
        search_count = sum(len(value) for value in searches.values() if isinstance(value, dict)) if isinstance(searches, dict) else 0
        delivery_count = sum(len(value) for value in deliveries.values() if isinstance(value, dict)) if isinstance(deliveries, dict) else 0

        def human_bytes(amount):
            amount = max(0, float(amount or 0))
            for unit in ("B", "KB", "MB", "GB", "TB"):
                if amount < 1024 or unit == "TB":
                    return f"{amount:.2f} {unit}"
                amount /= 1024
            return f"{amount:.2f} TB"

        uptime_seconds = max(0, int(time.monotonic() - _PROCESS_STARTED_AT))
        days, rem = divmod(uptime_seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        uptime = f"{days}d {hours}h {minutes}m {seconds}s"

        if psutil is not None:
            try:
                memory = psutil.virtual_memory().percent
                cpu = psutil.cpu_percent(interval=0.1)
                disk = psutil.disk_usage("/")
                ram_text = f"{memory:.1f}%"
                cpu_text = f"{cpu:.1f}%"
                runtime_disk = f"{human_bytes(disk.used)} used / {human_bytes(disk.free)} free"
            except Exception:
                ram_text = cpu_text = runtime_disk = "Unavailable"
        else:
            ram_text = cpu_text = runtime_disk = "Unavailable (install psutil)"

        db_storage = "Unavailable"
        try:
            from database.mongodb import _db
            db_stats = await store._run_db(lambda: _db().command("dbStats"))
            db_storage = human_bytes(db_stats.get("storageSize", db_stats.get("dataSize", 0)))
        except Exception:
            db_storage = "Unavailable"

        text = (
            "╭────[ DATABASE ]────⍟\n│\n"
            f"├⋟ ALL USERS ⋟\n`{user_count}`\n\n"
            f"├⋟ ALL GROUPS ⋟\n`{group_count}`\n\n"
            f"├⋟ ALL FILES ⋟\n`{file_count}`\n\n"
            f"├⋟ ALL DRAMAS ⋟\n`{drama_count}`\n\n"
            f"├⋟ DATABASE STORAGE ⋟\n`{db_storage}`\n\n"
            f"├⋟ RUNTIME DISK ⋟\n`{runtime_disk}`\n│\n"
            "├────[ 🤖 BOT DETAILS 🤖 ]────⍟\n│\n"
            f"├⋟ UPTIME ⋟\n`{uptime}`\n\n"
            f"├⋟ RAM ⋟\n`{ram_text}`\n\n"
            f"├⋟ CPU ⋟\n`{cpu_text}`\n\n"
            f"├⋟ BLOCKED USERS ⋟\n`{blocked}`\n\n"
            f"├⋟ TOTAL SEARCHES ⋟\n`{search_count}`\n\n"
            f"├⋟ FILE DELIVERIES ⋟\n`{delivery_count}`\n"
            "╰────────────────────⍟"
        )
        await query.message.edit_text(text, reply_markup=_back_home())

    @app.on_callback_query(filters.regex(r"^adm:text_filters$"))
    async def text_filters_panel(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        configured = await store.get("settings/text_filters") or {}
        if isinstance(configured, dict):
            items = list(configured.items())
        elif isinstance(configured, (list, tuple)):
            items = [(str(index), value) for index, value in enumerate(configured)]
        else:
            items = []
        rows = [[InlineKeyboardButton(f"Remove: {value.strip()[:40]}", callback_data=f"adm:text_filter_remove:{key}")]
                for key, value in items[:40] if isinstance(value, str) and value.strip()]
        rows.extend([[InlineKeyboardButton("Add filter text", callback_data="adm:text_filter_add")],
                     [InlineKeyboardButton("Back", callback_data="adm:home")]])
        await query.message.edit_text("Text filters\nSaved phrases are hidden from file-result buttons and copied captions.", reply_markup=_kb(rows))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:text_filter_add$"))
    async def add_text_filter(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        await ask_input(query, {"kind": "text_filter"}, "Send the word or phrase to hide from search-result buttons and file captions (up to 100 characters).")

    @app.on_callback_query(filters.regex(r"^adm:text_filter_remove:([A-Za-z0-9_-]{1,16})$"))
    async def remove_text_filter(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        key = query.matches[0].group(1)
        def remove(current):
            if isinstance(current, dict):
                current = dict(current)
                current.pop(key, None)
                return current
            if isinstance(current, list) and key.isdigit() and int(key) < len(current):
                return [value for index, value in enumerate(current) if index != int(key)]
            return current
        await store.transaction("settings/text_filters", remove)
        await query.answer("Filter removed")
        configured = await store.get("settings/text_filters") or {}
        if isinstance(configured, dict): items = list(configured.items())
        elif isinstance(configured, (list, tuple)): items = [(str(index), value) for index, value in enumerate(configured)]
        else: items = []
        rows = [[InlineKeyboardButton(f"Remove: {value.strip()[:40]}", callback_data=f"adm:text_filter_remove:{key}")]
                for key, value in items[:40] if isinstance(value, str) and value.strip()]
        rows.extend([[InlineKeyboardButton("Add filter text", callback_data="adm:text_filter_add")],
                     [InlineKeyboardButton("Back", callback_data="adm:home")]])
        await query.message.edit_text("Text filters\nSaved phrases are hidden from file-result buttons and copied captions.", reply_markup=_kb(rows))

    @app.on_callback_query(filters.regex(r"^adm:cancel_input$"))
    async def cancel_input(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        INPUTS.pop(query.from_user.id, None)
        await query.message.reply_text("Cancelled.")
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:(save|cancel):(price|limit|activate|expiry|text_filter):([a-f0-9]{8})$"))
    async def resolve_draft(_, query):
        if not await is_admin(query.from_user.id): return await deny(query)
        action, kind, token = query.matches[0].group(1), query.matches[0].group(2), query.matches[0].group(3)
        draft = DRAFTS.get((query.from_user.id, token))
        if not draft or draft.get("kind") != kind:
            return await query.answer("This action expired. Start again from /admin.", show_alert=True)
        if action == "cancel":
            DRAFTS.pop((query.from_user.id, token), None)
            await query.message.edit_text("Cancelled.")
            return await query.answer()
        if kind == "price":
            await store.set(f"settings/{draft['setting']}", draft["value"])
            await query.message.edit_text(f"Saved {draft['label']} price: ₹{draft['value']}.", reply_markup=_premium_buttons())
        elif kind == "limit":
            await store.set(f"settings/{draft['setting']}", draft["value"])
            await query.message.edit_text(f"Saved {draft['label']} limit: {draft['value']}.", reply_markup=_premium_buttons())
        elif kind == "text_filter":
            def add_filter(current):
                if isinstance(current, dict):
                    current = dict(current)
                elif isinstance(current, (list, tuple)):
                    current = {uuid.uuid4().hex[:8]: value for value in current if isinstance(value, str)}
                else:
                    current = {}
                current[draft["key"]] = draft["phrase"]
                return current
            await store.transaction("settings/text_filters", add_filter)
            await query.message.edit_text(f"Saved filter text: {draft['phrase']}", reply_markup=_kb([
                [InlineKeyboardButton("Open text filters", callback_data="adm:text_filters")],
                [InlineKeyboardButton("Back to admin panel", callback_data="adm:home")],
            ]))
        elif kind == "activate":
            from plugins.premium import activate_user_plan
            try:
                record = await activate_user_plan(app, draft["target"], draft["plan"], draft["days"], query.from_user.id)
            except (ValueError, TypeError) as exc:
                DRAFTS.pop((query.from_user.id, token), None)
                return await query.answer(str(exc), show_alert=True)
            await query.message.edit_text(f"{record['plan']} activated for user {draft['target']} through {record['expires_at']}.", reply_markup=_premium_buttons())
        elif kind == "expiry":
            uid, expiry = draft["target"], draft["expires_at"]
            await store.update(f"subscriptions/{uid}", {"expires_at": expiry, "updated_at": datetime.now(timezone.utc).isoformat(), "updated_by": str(query.from_user.id)})
            await store.update(f"premium_users/{uid}", {"expires_at": expiry, "updated_at": datetime.now(timezone.utc).isoformat()})
            try:
                await app.send_message(int(uid), f"Your premium expiry was updated to {expiry}.")
            except Exception:
                await store.update(f"premium_users/{uid}", {"notification_pending": True})
            await query.message.edit_text(f"Expiry updated for user {uid}: {expiry}.", reply_markup=_premium_buttons())
        DRAFTS.pop((query.from_user.id, token), None)
        await query.answer("Saved")

    @app.on_message(filters.text, group=-2)
    async def input_handler(_, message):
        if not message.from_user: return
        uid = message.from_user.id
        state = INPUTS.get(uid)
        if not state: return
        if time.monotonic() - state.get("created", 0) > 600:
            INPUTS.pop(uid, None)
            return
        if not await is_admin(uid):
            INPUTS.pop(uid, None)
            await message.reply_text("Not authorized.")
            raise StopPropagation
        raw = (message.text or "").strip()
        if raw.startswith("/"):
            command = raw.split(None, 1)[0].split("@", 1)[0].lower()
            if command == "/admin_cancel":
                INPUTS.pop(uid, None)
                for draft_key in [key for key in DRAFTS if key[0] == uid]:
                    DRAFTS.pop(draft_key, None)
                await message.reply_text("Pending admin input/confirmation cancelled.")
            raise StopPropagation
        kind = state["kind"]
        if kind == "log_channel":
            chat_type = str(getattr(getattr(message, "chat", None), "type", "")).lower().split(".")[-1]
            if chat_type != "private":
                await message.reply_text("For security, configure the log channel in a private chat with the bot.")
                raise StopPropagation
            if len(raw) > 256 or not raw:
                await message.reply_text("Send a valid channel ID or public username.")
                raise StopPropagation
            try:
                reference = int(raw) if re.fullmatch(r"-?\d+", raw) else raw if raw.startswith("@") else "@" + raw
                chat = await app.get_chat(reference)
                member = await app.get_chat_member(chat.id, "me")
                role = str(member.status).lower().split(".")[-1]
                if role not in {"administrator", "owner", "creator"}:
                    await message.reply_text("The bot must be an administrator in that channel before it can be used for logs.")
                    raise StopPropagation
                await app.send_message(chat.id, "Log channel connected. Bot indexing and history-scan activity will be reported here.")
                await store.set("settings/log_channel_id", int(chat.id))
                await store.set("settings/log_channel_title", getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id))
                INPUTS.pop(uid, None)
                await message.reply_text(f"Log channel added: {getattr(chat, 'title', None) or chat.id} ({chat.id}).", reply_markup=_kb([
                    [InlineKeyboardButton("Open log channel settings", callback_data="adm:log_channel")],
                    [InlineKeyboardButton("Back to admin panel", callback_data="adm:home")],
                ]))
            except StopPropagation:
                raise
            except Exception:
                await message.reply_text("Could not set that log channel. Check its ID/username, bot administrator status, and permission to post.")
            raise StopPropagation
        if kind == "auto_delete":
            lowered = raw.casefold()
            is_message = lowered.startswith("msg ") or lowered.startswith("msg:")
            duration_text = raw[3:].lstrip(" :") if is_message else raw
            try:
                seconds = parse_delete_after(duration_text) if not is_message else _parse_message_delete(duration_text)
            except ValueError as exc:
                await message.reply_text(str(exc))
                raise StopPropagation
            if is_message:
                await store.set("settings/message_delete_seconds", seconds or 0)
                INPUTS.pop(uid, None)
                text = "Bot message auto-delete is Off." if not seconds else f"Bot message auto-delete set to {format_duration(seconds)}."
            else:
                await store.set("settings/auto_delete_seconds", seconds or 0)
                INPUTS.pop(uid, None)
                text = "Automatic file deletion is Off." if not seconds else f"Automatic file deletion set to {raw}."
            await message.reply_text(text, reply_markup=_kb([
                [InlineKeyboardButton("Bot settings", callback_data="adm:bot_settings")],
                [InlineKeyboardButton("Back", callback_data="adm:home")],
            ]))
            raise StopPropagation
        if kind == "db_search_files":
            if len(raw) < 2 or len(raw) > 120:
                await message.reply_text("Search with at least 2 and at most 120 characters.")
                raise StopPropagation
            files = await store.get("files") or {}
            candidates = {}
            for file_uid, record in files.items() if isinstance(files, dict) else []:
                if not isinstance(record, dict): continue
                parts = [record.get(field) for field in ("movie_title", "series_name", "original_filename", "caption", "quality", "language", "format")]
                sources = record.get("sources") or []
                if isinstance(sources, dict): sources = list(sources.values())
                for source in sources:
                    if isinstance(source, dict):
                        parts.extend(source.get(field) for field in ("username", "uploader_username", "uploaded_by", "channel_title", "caption"))
                text = " ".join(str(part) for part in parts if part)
                candidates[str(file_uid)] = {**record, "search_title": record.get("movie_title") or record.get("series_name") or record.get("original_filename") or text, "search_text": text}
            matches = rank(raw, candidates, limit=10)
            if not matches:
                await message.reply_text("No indexed files matched those words. Try part of the filename, title, uploader, or caption.")
                raise StopPropagation
            token = uuid.uuid4().hex[:8]
            selections = []
            buttons = []
            for index, item in enumerate(matches):
                uid = str(item.get("id", ""))
                label = str(item.get("movie_title") or item.get("series_name") or item.get("original_filename") or item.get("search_title") or uid)
                quality = item.get("quality")
                if quality: label += f" · {quality}"
                label = label[:60]
                selections.append((uid, label))
                buttons.append([InlineKeyboardButton(label, callback_data=f"adm:dbsel:{token}:{index}")])
            DB_DELETE_SELECTIONS[(uid, token)] = selections
            INPUTS.pop(uid, None)
            buttons.append([InlineKeyboardButton("Cancel", callback_data="adm:cancel_input")])
            await message.reply_text(f"Found {len(matches)} matching file(s). Tap the file to delete it; a password will be required.", reply_markup=_kb(buttons))
            raise StopPropagation
        if kind in {"db_clear_all_password", "db_delete_selected_password"}:
            chat_type = str(getattr(getattr(message, "chat", None), "type", "")).lower().split(".")[-1]
            if chat_type != "private":
                await message.reply_text("For security, send the database deletion password only in a private chat with the bot.")
                raise StopPropagation
            try:
                await message.delete()
            except Exception:
                pass
            attempts, lock_until = DB_DELETE_ATTEMPTS.get(uid, (0, 0))
            if time.monotonic() < lock_until:
                INPUTS.pop(uid, None)
                await message.reply_text("Too many incorrect attempts. Try again later from Database settings.")
                raise StopPropagation
            if hashlib.sha256(raw.encode("utf-8")).hexdigest() != DELETE_PASSWORD_SHA256:
                attempts += 1
                if attempts >= 5:
                    DB_DELETE_ATTEMPTS[uid] = (0, time.monotonic() + 900)
                    INPUTS.pop(uid, None)
                    await message.reply_text("Too many incorrect attempts. Database deletion is locked for 15 minutes.")
                    raise StopPropagation
                DB_DELETE_ATTEMPTS[uid] = (attempts, 0)
                await message.reply_text("Incorrect password. No database files were deleted.")
                raise StopPropagation
            DB_DELETE_ATTEMPTS.pop(uid, None)
            try:
                if kind == "db_clear_all_password":
                    await _clear_file_database()
                    INPUTS.pop(uid, None)
                    DB_DELETE_SELECTIONS.clear()
                    await message.reply_text("All indexed file records and file search indexes were deleted.", reply_markup=_back_home())
                else:
                    target = str(state["target"])
                    await _delete_file(target)
                    INPUTS.pop(uid, None)
                    await message.reply_text(f"Deleted file record: {state.get('label', target)}", reply_markup=_back_home())
            except Exception:
                INPUTS.pop(uid, None)
                await message.reply_text("Database deletion failed. No success was reported; check MongoDB permissions and logs.")
            raise StopPropagation
        if kind == "assign_user":
            if not raw.isdigit():
                await message.reply_text("Enter a numeric Telegram user ID, or tap Cancel.")
                raise StopPropagation
            target = raw
            if not await store.get(f"users/{target}"):
                await message.reply_text("That user has not started the bot yet and cannot be notified. Ask them to open the bot, then retry.")
                raise StopPropagation
            state.update(kind="assign_days", target=target)
            await message.reply_text("How many days should the plan be active? Enter 1–3650.")
            raise StopPropagation
        if kind == "assign_days":
            if not raw.isdigit() or not 1 <= int(raw) <= 3650:
                await message.reply_text("Enter a whole number of days from 1 to 3650.")
                raise StopPropagation
            token = uuid.uuid4().hex[:8]
            plan, target, days = state["plan"], state["target"], int(raw)
            DRAFTS[(uid, token)] = {"kind": "activate", "plan": plan, "target": target, "days": days}
            INPUTS.pop(uid, None)
            await message.reply_text(f"Activate {plan} for user {target} for {days} days?", reply_markup=_kb([
                [InlineKeyboardButton("Yes, activate", callback_data=f"adm:save:activate:{token}"), InlineKeyboardButton("No, cancel", callback_data=f"adm:cancel:activate:{token}")]
            ]))
            raise StopPropagation
        if kind == "price":
            try: value = parse_price(raw)
            except ValueError as exc:
                await message.reply_text(str(exc))
                raise StopPropagation
            token = uuid.uuid4().hex[:8]
            key = state["plan_key"]
            DRAFTS[(uid, token)] = {"kind": "price", "setting": f"{key}_price_inr", "value": value, "label": state["label"]}
            INPUTS.pop(uid, None)
            await message.reply_text(f"Save {state['label']} price as ₹{value}?", reply_markup=_kb([
                [InlineKeyboardButton("Save", callback_data=f"adm:save:price:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:price:{token}")]
            ]))
            raise StopPropagation
        if kind == "limit":
            try: value = parse_limit(raw)
            except ValueError as exc:
                await message.reply_text(str(exc))
                raise StopPropagation
            token = uuid.uuid4().hex[:8]
            setting_key = f"{state['plan_key']}_limit" if state["limit_kind"] == "daily" else f"{state['plan_key']}_send_all_limit"
            DRAFTS[(uid, token)] = {"kind": "limit", "setting": setting_key, "value": value, "label": f"{PLANS[state['plan_key']][0]} {state['limit_kind']}"}
            INPUTS.pop(uid, None)
            await message.reply_text(f"Save {PLANS[state['plan_key']][0]} {state['limit_kind']} limit as {value}?", reply_markup=_kb([
                [InlineKeyboardButton("Save", callback_data=f"adm:save:limit:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:limit:{token}")]
            ]))
            raise StopPropagation
        if kind == "text_filter":
            if not raw or len(raw) > 100:
                await message.reply_text("Send a non-empty phrase up to 100 characters.")
                raise StopPropagation
            token = uuid.uuid4().hex[:8]
            DRAFTS[(uid, token)] = {"kind": "text_filter", "key": uuid.uuid4().hex[:8], "phrase": raw}
            INPUTS.pop(uid, None)
            await message.reply_text(f"Save this filter phrase?\n{raw}", reply_markup=_kb([
                [InlineKeyboardButton("Save", callback_data=f"adm:save:text_filter:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:text_filter:{token}")]
            ]))
            raise StopPropagation
        if kind == "expiry":
            try:
                day = datetime.strptime(raw, "%Y-%m-%d").date()
                expiry = datetime.combine(day, datetime_time.max, tzinfo=timezone.utc).isoformat()
                if datetime.fromisoformat(expiry) <= datetime.now(timezone.utc): raise ValueError
            except ValueError:
                await message.reply_text("Enter a future date in YYYY-MM-DD format.")
                raise StopPropagation
            token = uuid.uuid4().hex[:8]
            DRAFTS[(uid, token)] = {"kind": "expiry", "target": state["target"], "expires_at": expiry}
            INPUTS.pop(uid, None)
            await message.reply_text(f"Update expiry for user {state['target']} to {expiry}?", reply_markup=_kb([
                [InlineKeyboardButton("Update", callback_data=f"adm:save:expiry:{token}"), InlineKeyboardButton("Cancel", callback_data=f"adm:cancel:expiry:{token}")]
            ]))
            raise StopPropagation
