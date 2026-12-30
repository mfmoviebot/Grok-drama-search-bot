"""User entry point and functional inline user panel."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pyrogram import filters, ContinuePropagation
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from database.users import register_user, get_user, set_language
from database import requests as request_db
from database.mongodb import MongoStore
from helpers.localization import translate
from helpers.auto_delete import preserve_ephemeral_messages

store = MongoStore()


def _ist_date(value):
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return "—"


def _delivered_today(records, *, now=None):
    """Count successful delivery-log entries whose timestamp falls on today's IST date."""
    now = now or datetime.now(ZoneInfo("Asia/Kolkata"))
    today = now.astimezone(ZoneInfo("Asia/Kolkata")).date()
    values = records.values() if isinstance(records, dict) else records if isinstance(records, list) else ()
    count = 0
    for record in values:
        if not isinstance(record, dict) or not record.get("created_at"):
            continue
        try:
            created = datetime.fromisoformat(str(record["created_at"]).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created.astimezone(ZoneInfo("Asia/Kolkata")).date() == today:
                count += 1
        except (TypeError, ValueError):
            continue
    return count


def format_myplan(plan, plan_status, daily_limit, delivered_today, send_all_enabled, activation, expiry):
    daily = "Unlimited" if daily_limit is None else str(daily_limit)
    remaining = "Unlimited" if daily_limit is None else str(max(0, daily_limit - delivered_today))
    return (
        "💎 GROK DRAMA — MY PLAN\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🎟 Current Plan: {plan}\n"
        f"📌 Plan Status: {plan_status}\n"
        f"📦 Daily File Limit: {daily}\n"
        f"📤 Files Delivered Today: {delivered_today}\n"
        f"📊 Remaining Today: {remaining}\n"
        f"🚀 Send All: {'Yes' if send_all_enabled else 'No'}\n"
        f"🗓 Activation Date: {_ist_date(activation)}\n"
        f"⏳ Expiry Date: {_ist_date(expiry)}\n"
        "🌏 Timezone: Asia/Kolkata (IST)"
    )


def menu(language="en", group_url="https://t.me/"):
    labels = {
        "en": ("Add me to your group", "Help", "About"),
        "ml": ("എന്റെ ഗ്രൂപ്പിൽ ചേർക്കുക", "സഹായം", "വിവരം"),
        "ta": ("என்னை உங்கள் குழுவில் சேர்க்கவும்", "உதவி", "பற்றி"),
        "hi": ("मुझे अपने समूह में जोड़ें", "मदद", "जानकारी"),
    }.get(language, ("Add me to your group", "Help", "About"))
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(labels[0], url=group_url)],
        [InlineKeyboardButton(labels[1], callback_data="user:help"), InlineKeyboardButton(labels[2], callback_data="user:about")],
    ])


def register(app):
    async def send_menu(message, referral_source=None):
        prior = await get_user(message.from_user.id)
        profile = await register_user(message.from_user, referral_source=referral_source)
        if referral_source and not prior:
            from plugins.referral import record_start_referral
            await record_start_referral(message.from_user.id, referral_source)
        language = profile.get("language", "en")
        first = message.from_user.first_name or "there"
        welcome = translate("start", language, name=first)
        bot = await app.get_me()
        details = ("\n\nBot details: Search for drama titles by sending a title. Choose a file to receive it; use /myplan to view your limits."
                   if language != "ml" else
                   "\n\nബോട്ട് വിവരങ്ങൾ: ഡ്രാമയുടെ പേര് അയച്ച് തിരയുക. ഫയൽ തിരഞ്ഞെടുക്കുക; ഫയൽ ബോട്ടിന്റെ സ്വകാര്യ ചാറ്റിൽ ലഭിക്കും. പരിധികൾ കാണാൻ /myplan ഉപയോഗിക്കുക.")
        if getattr(bot, "username", None):
            details += f"\nBot: @{bot.username}"
        group_url = f"https://t.me/{bot.username}?startgroup=true"
        with preserve_ephemeral_messages():
            await message.reply_text(welcome + details, reply_markup=menu(language, group_url))

    @app.on_message(filters.command(["start", "menu"]))
    async def start(_, message):
        args = getattr(message, "command", [])
        payload = args[1] if len(args) > 1 else None
        if payload and payload.startswith(("file_", "fn_")):
            # Group result button -> one-time, user-bound file selection -> PM.
            # Never copy the selected file into the group itself.
            try:
                saved = await store.get(f"pm_file/{payload}")
            except Exception:
                saved = None
            if not isinstance(saved, dict) or not saved.get("search_query"):
                return await message.reply_text("This file link has expired. Please search again in the group.")
            created_at = saved.get("created_at")
            try:
                created = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - created).total_seconds() > 24 * 60 * 60:
                    await store.delete(f"pm_file/{payload}")
                    return await message.reply_text("This file link has expired. Please search again in the group.")
            except (TypeError, ValueError):
                return await message.reply_text("This file link is invalid. Please search again in the group.")
            if not getattr(message, "from_user", None):
                return await message.reply_text("Open the file link in a private chat with the bot.")
            if int(saved.get("user_id") or 0) != int(message.from_user.id):
                return await message.reply_text(
                    "This isn’t your button. Search for the title yourself to get your own file links."
                )
            await store.delete(f"pm_file/{payload}")
            from plugins.search import deliver_search_in_pm
            return await deliver_search_in_pm(_, message, saved["search_query"])
        if payload and payload.startswith("search_"):
            # Group search -> PM: continue the search here so files arrive in PM.
            try:
                saved = await store.get(f"pm_search/{payload}")
            except Exception:
                saved = None
            if isinstance(saved, dict) and saved.get("query"):
                if int(saved.get("user_id") or 0) == int(message.from_user.id):
                    await store.delete(f"pm_search/{payload}")
                    from plugins.search import deliver_search_in_pm
                    return await deliver_search_in_pm(_, message, saved["query"])
                return await message.reply_text("This search link belongs to another user. Please send the title here to search.")
            return await message.reply_text("This search link has expired. Please send the title again to search.")
        referral = payload if payload and payload.startswith("ref_") else None
        await send_menu(message, referral)

    @app.on_message(filters.command("help"))
    async def help_cmd(_, message):
        profile = await get_user(message.from_user.id) if message.from_user else None
        lang = (profile or {}).get("language", "en")
        text = ("Send a drama title to search. User commands: /start, /menu, /help, /about, /myplan, /mystats, /history, /searchhistory, /clearhistory, /recent, /language, /plans, /premium, /request title, /myrequests, /referral. Admin commands are shown only in registered admins’ private command menu.")
        if lang == "ml":
            text = "ഡ്രാമയുടെ പേര് അയച്ച് തിരയുക. കമാൻഡുകൾ: /start, /menu, /help, /myplan, /mystats, /history, /searchhistory, /clearhistory, /recent, /language, /plans, /premium, /request, /myrequests, /referral."
        await message.reply_text(text)

    @app.on_message(filters.command(["myplan", "mystats", "history", "about", "language"]))
    async def user_account_commands(_, message):
        if not message.from_user: return
        from database.premium import get_subscription, is_premium
        from database.mongodb import MongoStore
        data = MongoStore()
        user_id = message.from_user.id
        if message.command[0] == "about":
            return await message.reply_text(translate("about", (await get_user(user_id) or {}).get("language", "en")))
        if message.command[0] == "language":
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("English", callback_data="lang:en"), InlineKeyboardButton("മലയാളം", callback_data="lang:ml")], [InlineKeyboardButton("தமிழ்", callback_data="lang:ta"), InlineKeyboardButton("हिन्दी", callback_data="lang:hi")]])
            return await message.reply_text("Choose your language:", reply_markup=keyboard)
        if message.command[0] == "history":
            if len(message.command) > 1:
                # Admin channel-history scans are handled by history_scanner.
                raise ContinuePropagation
            rows = await data.get(f"search_history/{user_id}") or {}
            items = sorted((x for x in rows.values() if isinstance(x, dict)), key=lambda x: x.get("created_at", ""), reverse=True)[:10]
            return await message.reply_text("Search history:\n" + "\n".join(f"• {x.get('query', '')}" for x in items) if items else "No search history.")
        if message.command[0] == "myplan":
            try:
                sub = await get_subscription(user_id)
                profile = await get_user(user_id) or {}
                settings = await data.get("settings") or {}
                daily_usage = await data.get(f"usage_stats/daily_deliveries/{user_id}") or {}
                send_all_usage = await data.get(f"usage_stats/daily_send_all/{user_id}") or {}
                history_rows = await data.get(f"subscription_history/{user_id}") or {}
            except Exception:
                return await message.reply_text("⚠️ Subscription information is temporarily unavailable. Please try /myplan again shortly.")

            sub = sub if isinstance(sub, dict) else {}
            now = datetime.now(timezone.utc)
            expiry = sub.get("expires_at")
            try:
                expiry_dt = datetime.fromisoformat(str(expiry).replace("Z", "+00:00")) if expiry else None
                if expiry_dt and expiry_dt.tzinfo is None:
                    expiry_dt = expiry_dt.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                expiry_dt = None
            active = sub.get("status") == "active" and expiry_dt is not None and expiry_dt > now
            previously_subscribed = bool(sub) and (sub.get("status") != "active" or expiry_dt is None or expiry_dt <= now)
            plan = str(sub.get("plan") or "FREE").upper().replace("_", " ") if active else "FREE"
            if plan == "PRO MAX":
                plan = "ULTRA"
            if plan not in {"FREE", "PRO", "ULTRA"}:
                plan = "PRO"
            plan_status = "Active" if active or not previously_subscribed else "Expired"
            plan_key = "pro_max" if plan == "ULTRA" else plan.lower()
            raw_limit = settings.get(f"{plan_key}_limit") if isinstance(settings, dict) else None
            defaults = {"FREE": 5, "PRO": 5000, "ULTRA": None}
            if raw_limit is None:
                daily_limit = defaults[plan]
            elif str(raw_limit).strip().casefold() in {"unlimited", "none"}:
                daily_limit = None
            else:
                try:
                    daily_limit = max(0, int(raw_limit))
                except (TypeError, ValueError):
                    daily_limit = defaults[plan]
            today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
            delivered = int(daily_usage.get("count", 0)) if isinstance(daily_usage, dict) and daily_usage.get("date") == today_ist else 0
            raw_send_all = settings.get(f"{plan_key}_send_all_limit") if isinstance(settings, dict) else None
            if raw_send_all is None:
                send_all_limit = {"FREE": 0, "PRO": 5, "ULTRA": None}[plan]
            elif str(raw_send_all).strip().casefold() in {"unlimited", "none"}:
                send_all_limit = None
            else:
                try:
                    send_all_limit = max(0, int(raw_send_all))
                except (TypeError, ValueError):
                    send_all_limit = {"FREE": 0, "PRO": 5, "ULTRA": None}[plan]
            send_all_used = int(send_all_usage.get("count", 0)) if isinstance(send_all_usage, dict) and send_all_usage.get("date") == today_ist else 0
            send_all_enabled = send_all_limit is None or send_all_used < send_all_limit

            activation = sub.get("activated_at") or sub.get("approved_at")
            if not activation and isinstance(history_rows, dict):
                history = [row for row in history_rows.values() if isinstance(row, dict)]
                history.sort(key=lambda row: str(row.get("activated_at") or row.get("starts_at") or ""), reverse=True)
                if history:
                    activation = history[0].get("activated_at") or history[0].get("starts_at")
            if not activation:
                activation = profile.get("registered_at")

            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("💎 BUY PREMIUM", callback_data="user:premium")],
                [InlineKeyboardButton("✖ CLOSE", callback_data=f"myplan:close:{user_id}")],
            ])
            return await message.reply_text(
                format_myplan(
                    plan, plan_status, daily_limit, delivered, send_all_enabled, activation,
                    expiry if sub else None,
                ),
                reply_markup=keyboard,
            )
        sub = await get_subscription(user_id) or {}
        profile = await get_user(user_id) or {}
        usage = await data.get(f"usage_stats/user_deliveries/{user_id}") or {}
        searches = await data.get(f"search_history/{user_id}") or {}
        return await message.reply_text(f"Telegram ID: {user_id}\nUsername: @{profile.get('username') or '—'}\nJoin date: {profile.get('registered_at', '—')}\nPlan: {sub.get('plan', 'FREE')}\nDaily deliveries: {len(usage)}\nSearches: {len(searches)}")

    @app.on_callback_query(filters.regex(r"^user:(search|premium|account|requests|history|recent|referral|language|help|about)$"))
    async def user_action(_, query):
        profile = await get_user(query.from_user.id) or {}
        action = query.matches[0].group(1)
        if action == "search":
            await query.answer("Send a drama title as a message.", show_alert=True)
        elif action == "premium":
            from plugins.premium import plan_keyboard
            owner_url = await store.get("settings/admin_url")
            keyboard = plan_keyboard(owner_url, {
                "pro": await store.get("settings/pro_price_inr"),
                "pro_max": await store.get("settings/pro_max_price_inr"),
            })
            if keyboard:
                await query.message.reply_text("SELECT YOUR PREMIUM PLAN", reply_markup=keyboard)
            else:
                await query.message.reply_text("Premium contact is currently unavailable. Please try again later.")
            await query.answer()
        elif action == "account":
            from database.premium import get_subscription, is_premium
            subscription = await get_subscription(query.from_user.id) or {}
            plan = subscription.get("plan", "FREE") if await is_premium(query.from_user.id) else "FREE"
            await query.message.reply_text(f"Telegram ID: {query.from_user.id}\nUsername: @{profile.get('username') or '—'}\nJoin date: {profile.get('registered_at', '—')}\nPlan: {plan}\nPremium expiry: {subscription.get('expires_at', '—') if plan != 'FREE' else '—'}")
            await query.answer()
        elif action == "requests":
            rows = await request_db.list_user_requests(query.from_user.id, limit=10)
            text = "Your requests:\n" + "\n".join(f"• {r['text']} — {r['status']}" for r in rows) if rows else "You have no requests. Submit with /request title."
            await query.message.reply_text(text)
            await query.answer()
        elif action == "history":
            rows = await store.get(f"search_history/{query.from_user.id}") or {}
            items = sorted((x for x in rows.values() if isinstance(x, dict)), key=lambda x: x.get("created_at", ""), reverse=True)[:10]
            text = "Search history:\n" + "\n".join(f"• {x.get('query', '')}" for x in items) if items else "No search history."
            await query.message.reply_text(text + "\nUse /clearhistory to erase it.")
            await query.answer()
        elif action == "recent":
            rows = await store.get(f"recently_viewed/{query.from_user.id}") or {}
            items = sorted((x for x in rows.values() if isinstance(x, dict)), key=lambda x: x.get("viewed_at", ""), reverse=True)[:10]
            text = "Recently viewed:\n" + "\n".join(f"• {x.get('title', 'Media')}" for x in items) if items else "Nothing viewed yet."
            await query.message.reply_text(text)
            await query.answer()
        elif action == "referral":
            me = await app.get_me()
            from database.referrals import get_referral_count
            count = await get_referral_count(str(query.from_user.id))
            await query.message.reply_text(f"Your referral link: https://t.me/{me.username}?start=ref_{query.from_user.id}\nAttributed signups: {count}")
            await query.answer()
        elif action == "language":
            await query.message.reply_text("Choose your language:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("English", callback_data="lang:en"), InlineKeyboardButton("മലയാളം", callback_data="lang:ml")], [InlineKeyboardButton("தமிழ்", callback_data="lang:ta"), InlineKeyboardButton("हिन्दी", callback_data="lang:hi")]]))
            await query.answer()
        elif action == "help":
            await query.message.reply_text("Send a title to search. Use /request title to request media; /myrequests to review your requests.")
            await query.answer()
        else:
            await query.message.reply_text(translate("about", profile.get("language", "en")))
            await query.answer()

    @app.on_callback_query(filters.regex(r"^myplan:close:(\d{1,20})$"))
    async def close_myplan(_, query):
        owner_id = int(query.matches[0].group(1))
        if query.from_user.id != owner_id:
            return await query.answer("This plan card belongs to another user.", show_alert=True)
        await query.message.delete()
        await query.answer("Closed")

    @app.on_callback_query(filters.regex(r"^lang:(en|ml|ta|hi)$"))
    async def choose_language(_, query):
        language = query.matches[0].group(1)
        await set_language(query.from_user.id, language)
        with preserve_ephemeral_messages():
            await query.message.edit_text("Language saved. Use /start to open the panel.")
        await query.answer("Saved")
