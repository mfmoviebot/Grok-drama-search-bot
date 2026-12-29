"""Owner/admin controls for channel indexing configuration."""
import time
from pyrogram import StopPropagation, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from database.channels import list_channels, save_channel, remove_channel
from database.force_sub import (
    force_sub_chat_reference,
    list_force_sub_channels,
    parse_force_sub_input,
    remove_force_sub_channel,
    save_force_sub_channel,
)
from database.mongodb import MongoStore
from datetime import datetime, timezone
from helpers.permissions import is_admin as has_admin_access

store = MongoStore()


async def broadcast_message(message, users):
    sent = 0
    failed = 0
    skipped = 0
    for uid, user in (users.items() if isinstance(users, dict) else ()):
        if isinstance(user, dict) and user.get("status") == "blocked":
            skipped += 1
            continue
        try:
            await message.copy(int(uid))
            sent += 1
        except Exception:
            failed += 1
    return sent, failed, skipped


def register(app, cfg):
    pending_add_channel = {}
    pending_force_sub = {}
    pending_db_add = {}
    pending_broadcast = {}

    async def is_admin(uid):
        return await has_admin_access(uid, cfg.owner_id, cfg.admin_ids)

    async def add_verified_channel(message, reference):
        if not reference or len(reference) > 256 or any(ch.isspace() for ch in reference):
            return await message.reply_text("Send one channel ID (for example, -1001234567890) or public username (for example, @mychannel).")
        try:
            chat = await app.get_chat(reference)
            member = await app.get_chat_member(chat.id, "me")
            status = str(member.status).lower().split(".")[-1]
            if status not in ("administrator", "owner", "creator"):
                return await message.reply_text("Add the bot as a channel administrator first, then try again.")
            await save_channel(chat.id, chat.title or str(chat.id), chat.username, True)
            await store.update("channel_indexing/" + str(chat.id), {"enabled": True, "last_configured_at": datetime.now(timezone.utc).isoformat()})
            await message.reply_text(f"Channel verified and enabled for automatic indexing: {chat.title} ({chat.id}). New file posts will be saved to the database automatically.")
        except Exception:
            await message.reply_text("Could not verify this channel. Check its ID/username and make sure the bot is an administrator there.")

    async def reject(query):
        await query.answer("Not authorized", show_alert=True)

    @app.on_message(filters.command("admin"))
    async def panel(_, message):
        if not message.from_user or not await is_admin(message.from_user.id):
            return
        from helpers.maintenance import is_maintenance_on
        maintenance_label = "Maintenance: ON" if await is_maintenance_on() else "Maintenance: OFF"
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Premium", callback_data="adm:premium")],
            [InlineKeyboardButton("Database channels", callback_data="adm:channels")],
            [InlineKeyboardButton("Database settings", callback_data="adm:db_settings")],
            [InlineKeyboardButton("Bot settings", callback_data="adm:bot_settings")],
            [InlineKeyboardButton(maintenance_label, callback_data="adm:bot_settings")],
            [InlineKeyboardButton("Log channel", callback_data="adm:log_channel")],
            [InlineKeyboardButton("Force-subscribe channels", callback_data="adm:force_sub")],
            [InlineKeyboardButton("Broadcast", callback_data="adm:broadcast")],
            [InlineKeyboardButton("Text filters", callback_data="adm:text_filters")],
            [InlineKeyboardButton("Status", callback_data="adm:status")],
            [InlineKeyboardButton("Indexing dashboard", callback_data="adm:stats")],
            *([[InlineKeyboardButton("Manage admins (Owner)", callback_data="adm:admins")]] if message.from_user.id == cfg.owner_id else []),
            [InlineKeyboardButton("Close", callback_data="adm:close")],
        ])
        await message.reply_text("Grok Drama Search Bot — Admin Panel", reply_markup=keyboard)

    @app.on_callback_query(filters.regex(r"^adm:add_db$"))
    async def add_db_channel_prompt(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        pending_db_add[query.from_user.id] = {"stage": "input", "expires": time.monotonic() + 600}
        await query.message.reply_text("Send the channel ID or public username to add. The bot must be a channel administrator.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="adm:dbadd_cancel")]]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:dbadd_(confirm|cancel)$"))
    async def db_add_decision(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        action = query.matches[0].group(1)
        draft = pending_db_add.get(query.from_user.id) or {}
        if action == "cancel":
            pending_db_add.pop(query.from_user.id, None)
            await query.message.edit_text("Channel addition cancelled.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Database channels", callback_data="adm:channels")]]))
            return await query.answer()
        channel = draft.get("channel")
        if not channel:
            return await query.answer("No verified channel is waiting to be added.", show_alert=True)
        await save_channel(channel["id"], channel["title"], channel.get("username"), True)
        await store.update("channel_indexing/" + str(channel["id"]), {"enabled": True, "last_configured_at": datetime.now(timezone.utc).isoformat()})
        pending_db_add.pop(query.from_user.id, None)
        await query.message.edit_text(f"Database channel added: {channel['title']} ({channel['id']}). New file posts will be indexed automatically.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Open channels", callback_data="adm:channels")]]))
        await query.answer("Added")

    @app.on_callback_query(filters.regex(r"^adm:broadcast$"))
    async def broadcast_prompt(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        pending_broadcast[query.from_user.id] = time.monotonic() + 600
        await query.message.reply_text("Send the broadcast text, photo, or video in your next message. Use /admin_cancel to cancel.")
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:force_sub$"))
    async def force_sub_panel(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        channels = await list_force_sub_channels()
        buttons = []
        for cid, ch in sorted(channels.items(), key=lambda pair: str(pair[1].get("title", "")).lower()):
            buttons.append([InlineKeyboardButton("Remove " + str(ch.get("title", cid))[:45], callback_data=f"adm:fsremove:{cid}")])
        buttons.extend([
            [InlineKeyboardButton("Add channel", callback_data="adm:fsadd")],
            [InlineKeyboardButton("Back", callback_data="adm:home")],
        ])
        await query.message.edit_text("Force-subscribe channels\nUsers must join every enabled channel here before a file is delivered. Add a channel ID or username, optionally followed by its Telegram join URL. The bot must be an administrator there.", reply_markup=InlineKeyboardMarkup(buttons))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:fsadd$"))
    async def force_sub_add_prompt(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        pending_force_sub[query.from_user.id] = time.monotonic() + 600
        await query.message.reply_text("Send a channel ID or username, optionally followed by its Telegram join URL. Examples:\n-1001234567890 https://t.me/+invite_link\n@mychannel\nThe bot must be an administrator in that channel.")
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:fsremove:(-?\d+)$"))
    async def force_sub_remove(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        await remove_force_sub_channel(query.matches[0].group(1))
        await query.answer("Force-subscribe channel removed")
        channels = await list_force_sub_channels()
        buttons = [[InlineKeyboardButton("Remove " + str(ch.get("title", cid))[:45], callback_data=f"adm:fsremove:{cid}")] for cid, ch in channels.items()]
        buttons.extend([[InlineKeyboardButton("Add channel", callback_data="adm:fsadd")], [InlineKeyboardButton("Back", callback_data="adm:home")]])
        await query.message.edit_reply_markup(InlineKeyboardMarkup(buttons))

    @app.on_callback_query(filters.regex(r"^adm:(channels|stats|close)$"))
    async def panel_actions(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        action = query.matches[0].group(1)
        if action == "close":
            await query.message.delete()
            return await query.answer()
        if action == "stats":
            files = await store.get("usage_stats/indexing") or {}
            channels = await list_channels()
            text = ("Indexing Dashboard\n"
                    f"Active channels: {sum(bool(v.get('enabled', True)) for v in channels.values())}\n"
                    f"Indexed count: {files.get('indexed', '—')}\n"
                    f"Pending review: {files.get('pending', '—')}\n"
                    f"Failed: {files.get('failed', '—')}\n"
                    f"Last indexed: {files.get('last_indexed_at', '—')}")
            return await query.message.edit_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="adm:channels")]]))
        data = await list_channels()
        buttons = []
        for cid, channel in sorted(data.items(), key=lambda x: x[1].get("title", "").lower()):
            state = "Enabled" if channel.get("enabled", True) else "Disabled"
            buttons.append([InlineKeyboardButton(f"{channel.get('title', cid)} · {state}", callback_data=f"adm:toggle:{cid}")])
            buttons.append([InlineKeyboardButton(f"Remove {channel.get('title', cid)}", callback_data=f"adm:remove:{cid}")])
        buttons.append([InlineKeyboardButton("Add channel", callback_data="adm:add_db")])
        buttons.append([InlineKeyboardButton("Refresh", callback_data="adm:channels"), InlineKeyboardButton("Back", callback_data="adm:home")])
        text = "Database channels\nAdd or delete channels here. The bot must be a channel administrator. Use /addchannel -1001234567890 or /addchannel @mychannel. You can also send /addchannel first and then send the ID or username. Toggle or remove a channel below; removing it keeps indexed files."
        await query.message.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:home$"))
    async def back_home(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        from helpers.maintenance import is_maintenance_on
        maintenance_label = "Maintenance: ON" if await is_maintenance_on() else "Maintenance: OFF"
        await query.message.edit_text("Grok Drama Search Bot — Admin Panel", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Premium", callback_data="adm:premium")],
            [InlineKeyboardButton("Database channels", callback_data="adm:channels")],
            [InlineKeyboardButton("Database settings", callback_data="adm:db_settings")],
            [InlineKeyboardButton("Bot settings", callback_data="adm:bot_settings")],
            [InlineKeyboardButton(maintenance_label, callback_data="adm:bot_settings")],
            [InlineKeyboardButton("Log channel", callback_data="adm:log_channel")],
            [InlineKeyboardButton("Force-subscribe channels", callback_data="adm:force_sub")],
            [InlineKeyboardButton("Broadcast", callback_data="adm:broadcast")],
            [InlineKeyboardButton("Text filters", callback_data="adm:text_filters")],
            [InlineKeyboardButton("Status", callback_data="adm:status")],
            [InlineKeyboardButton("Indexing dashboard", callback_data="adm:stats")],
            *([[InlineKeyboardButton("Manage admins (Owner)", callback_data="adm:admins")]] if query.from_user.id == cfg.owner_id else []),
        ]))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^adm:(toggle|remove):(-?\d+)$"))
    async def channel_action(_, query):
        if not await is_admin(query.from_user.id):
            return await reject(query)
        action, cid = query.matches[0].group(1), query.matches[0].group(2)
        channels = await list_channels()
        current = channels.get(cid)
        if not current:
            await query.answer("Channel no longer exists", show_alert=True)
            return
        if action == "remove":
            await remove_channel(cid)  # Indexed file records intentionally remain.
            await query.answer("Channel removed; indexed files were retained.")
        else:
            await save_channel(int(cid), current.get("title", cid), current.get("username"), not current.get("enabled", True))
            await query.answer("Channel status updated")
        # Render the updated listing inline without depending on a second click.
        channels = await list_channels()
        buttons = []
        for key, item in sorted(channels.items(), key=lambda x: x[1].get("title", "").lower()):
            label = "Enabled" if item.get("enabled", True) else "Disabled"
            buttons.append([InlineKeyboardButton(f"{item.get('title', key)} · {label}", callback_data=f"adm:toggle:{key}")])
            buttons.append([InlineKeyboardButton(f"Remove {item.get('title', key)}", callback_data=f"adm:remove:{key}")])
        buttons.append([InlineKeyboardButton("Back", callback_data="adm:home")])
        await query.message.edit_reply_markup(InlineKeyboardMarkup(buttons))

    @app.on_message(filters.command("addchannel"))
    async def add_channel(_, message):
        if not message.from_user or not await is_admin(message.from_user.id):
            return
        if len(message.command) < 2:
            pending_add_channel[message.from_user.id] = time.monotonic() + 600
            return await message.reply_text("Send the channel ID (for example, -1001234567890) or public username (for example, @mychannel) in your next message. The bot must be a channel administrator.")
        await add_verified_channel(message, message.command[1].strip())

    @app.on_message(filters.all, group=-1)
    async def add_channel_reply(_, message):
        if not message.from_user:
            return
        broadcast_expires = pending_broadcast.get(message.from_user.id)
        if broadcast_expires is not None:
            if time.monotonic() >= broadcast_expires:
                pending_broadcast.pop(message.from_user.id, None)
            elif getattr(message, "text", None) and message.text.lstrip().startswith("/admin_cancel"):
                pending_broadcast.pop(message.from_user.id, None)
                await message.reply_text("Broadcast cancelled.")
                raise StopPropagation
            else:
                pending_broadcast.pop(message.from_user.id, None)
                if not await is_admin(message.from_user.id):
                    await message.reply_text("Not authorized.")
                    raise StopPropagation
                users = await store.get("users") or {}
                sent, failed, skipped = await broadcast_message(message, users)
                await message.reply_text(f"Broadcast complete. Sent: {sent}\nFailed: {failed}\nBlocked/skipped: {skipped}")
                raise StopPropagation
        db_state = pending_db_add.get(message.from_user.id)
        if db_state and db_state.get("stage") == "input":
            if time.monotonic() >= db_state.get("expires", 0):
                pending_db_add.pop(message.from_user.id, None)
                return
            if not message.text:
                return
            if message.text.lstrip().startswith("/"):
                pending_db_add.pop(message.from_user.id, None)
                await message.reply_text("Channel addition cancelled. Tap Add channel in /admin to try again.")
                raise StopPropagation
            if not await is_admin(message.from_user.id):
                pending_db_add.pop(message.from_user.id, None)
                await message.reply_text("Not authorized.")
                raise StopPropagation
            try:
                chat = await app.get_chat(message.text.strip())
                member = await app.get_chat_member(chat.id, "me")
                status = str(member.status).lower().split(".")[-1]
                if status not in ("administrator", "owner", "creator"):
                    pending_db_add.pop(message.from_user.id, None)
                    await message.reply_text("Add the bot as a channel administrator first, then retry from /admin.")
                else:
                    pending_db_add[message.from_user.id] = {"stage": "confirm", "channel": {"id": int(chat.id), "title": chat.title or str(chat.id), "username": chat.username}}
                    await message.reply_text(f"Add {chat.title} ({chat.id}) to database channels?", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Add", callback_data="adm:dbadd_confirm"), InlineKeyboardButton("Cancel", callback_data="adm:dbadd_cancel")]]))
            except Exception:
                pending_db_add.pop(message.from_user.id, None)
                await message.reply_text("Could not verify the channel. Check its ID/username and bot admin permissions.")
            raise StopPropagation
        fs_expires = pending_force_sub.get(message.from_user.id)
        if fs_expires and time.monotonic() < fs_expires and message.text and not message.text.lstrip().startswith("/"):
            pending_force_sub.pop(message.from_user.id, None)
            if not await is_admin(message.from_user.id):
                await message.reply_text("Not authorized.")
                raise StopPropagation
            try:
                reference, invite_link = parse_force_sub_input(message.text)
                chat = await app.get_chat(force_sub_chat_reference(reference))
                member = await app.get_chat_member(chat.id, "me")
                raw_status = getattr(member, "status", "")
                status = str(getattr(raw_status, "value", raw_status)).strip().lower().rsplit(".", 1)[-1]
                if status not in ("administrator", "owner", "creator"):
                    await message.reply_text("Add the bot as a channel administrator first, then try again.")
                else:
                    await save_force_sub_channel(chat.id, chat.title or str(chat.id), chat.username, invite_link or getattr(chat, "invite_link", None))
                    await message.reply_text(f"Force-subscribe channel enabled: {chat.title} ({chat.id})")
            except ValueError as exc:
                await message.reply_text(str(exc))
            except Exception:
                await message.reply_text("Could not verify channel. Check the ID/username and ensure the bot is an administrator.")
            raise StopPropagation
        if fs_expires:
            pending_force_sub.pop(message.from_user.id, None)
        expires_at = pending_add_channel.get(message.from_user.id)
        if not expires_at:
            return
        if time.monotonic() >= expires_at:
            pending_add_channel.pop(message.from_user.id, None)
            return
        if not message.text or message.text.lstrip().startswith("/"):
            return
        pending_add_channel.pop(message.from_user.id, None)
        if not await is_admin(message.from_user.id):
            await message.reply_text("Not authorized.")
            raise StopPropagation
        await add_verified_channel(message, message.text.strip())
        raise StopPropagation

    @app.on_message(filters.command(["channels", "listchannels"]))
    async def show_channels(_, message):
        if not message.from_user or not await is_admin(message.from_user.id):
            return
        data = await list_channels()
        text = "\n".join(f"{key}: {v.get('title', 'Untitled')} — {'enabled' if v.get('enabled', True) else 'disabled'}" for key, v in data.items())
        await message.reply_text(text or "No database channels configured.")
