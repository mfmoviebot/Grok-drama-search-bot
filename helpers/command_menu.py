"""Telegram command menus for user and administrator workflows."""
import logging

from pyrogram.types import BotCommand, BotCommandScopeChatMember

log = logging.getLogger(__name__)

_BASE = [
    ("start", "Open the main menu"), ("menu", "Open the main menu"),
    ("help", "Show help"), ("about", "About Grok Drama Search Bot"),
    ("myplan", "View your plan and expiry"), ("mystats", "View your search and delivery statistics"),
    ("history", "View search history"), ("language", "Choose English, Malayalam, Tamil, or Hindi"),
    ("premium", "Contact the owner about PRO plans"), ("request", "Request a series"),
    ("myrequests", "View your requests"), ("recent", "View recently selected titles"),
    ("referral", "Get your referral link"),
]
_LANGUAGES = {
    "en": ["Open the main menu", "Open the main menu", "Show help", "About Grok Drama Search Bot", "View your plan and expiry", "View your search and delivery statistics", "View search history", "Choose English, Malayalam, Tamil, or Hindi", "Contact the owner about PRO plans", "Request a series", "View your requests", "View recently selected titles", "Get your referral link"],
    "ml": ["പ്രധാന മെനു തുറക്കുക", "പ്രധാന മെനു തുറക്കുക", "സഹായം കാണുക", "Grok Drama Search Bot വിവരങ്ങൾ", "പ്ലാനും കാലാവധിയും കാണുക", "തിരച്ചിലും ഡെലിവറി വിവരങ്ങളും കാണുക", "തിരച്ചിൽ ചരിത്രം കാണുക", "ഭാഷ തിരഞ്ഞെടുക്കുക", "പ്രീമിയത്തിനായി ഉടമയെ ബന്ധപ്പെടുക", "സീരീസ് ആവശ്യപ്പെടുക", "അഭ്യർത്ഥനകൾ കാണുക", "അടുത്തിടെ തിരഞ്ഞത് കാണുക", "റഫറൽ ലിങ്ക് നേടുക"],
    "ta": ["முதன்மை மெனுவைத் திறக்க", "முதன்மை மெனுவைத் திறக்க", "மதிப்பைப் பார்க்க", "Grok Drama Search Bot பற்றி", "திட்டம் மற்றும் காலாவதியைப் பார்க்க", "தேடல் மற்றும் அனுப்பல் புள்ளிவிவரங்கள்", "தேடல் வரலாற்றைப் பார்க்க", "மொழியைத் தேர்ந்தெடுக்க", "பிரீமியத்திற்கு உரிமையாளரைத் தொடர்புகொள்ள", "தொடரைக் கோர", "கோரிக்கைகளைப் பார்க்க", "சமீபத்தில் தேர்ந்தவற்றைப் பார்க்க", "பரிந்துரை இணைப்பைப் பெற"],
    "hi": ["मुख्य मेनू खोलें", "मुख्य मेनू खोलें", "मदद देखें", "Grok Drama Search Bot के बारे में", "प्लान और समाप्ति देखें", "खोज और डिलीवरी आँकड़े देखें", "खोज इतिहास देखें", "भाषा चुनें", "प्रीमियम के लिए मालिक से संपर्क करें", "सीरीज़ का अनुरोध करें", "अपने अनुरोध देखें", "हाल में चुने शीर्षक देखें", "रेफ़रल लिंक पाएँ"],
}
_ADMIN = [
    ("admin", "Open the admin panel"),
    ("addchannel", "Add a database channel: /addchannel @channel"),
    ("channels", "List database channels"),
    ("listchannels", "List database channels"),
    ("history", "Admin: scan a channel or post-link history"),
    ("save_db", "Start indexing a registered database channel"),
    ("history_status", "Show channel indexing progress and counts"),
    ("history_cancel", "Cancel a channel history scan"),
    ("history_resume", "Resume a cancelled or failed history scan"),
    ("history_logs", "Show recent scan logs for a channel"),
    ("admin_status", "Show bot users, files, searches and deliveries"),
    ("admin_indexing", "Show channel indexing dashboard"),
    ("admin_channels", "List configured database channels"),
    ("admin_addchannel", "Add channel: /admin_addchannel @channel"),
    ("admin_channel_enable", "Enable channel: /admin_channel_enable ID"),
    ("admin_channel_disable", "Disable channel: /admin_channel_disable ID"),
    ("admin_channel_remove", "Remove channel: /admin_channel_remove ID"),
    ("admin_db_settings", "Show database cleanup commands"),
    ("admin_db_clear", "Clear file database; confirmation required"),
    ("admin_db_delete", "Find file to delete: /admin_db_delete words"),
    ("admin_bot_settings", "Show automatic file deletion setting"),
    ("admin_auto_delete", "Set auto-delete: /admin_auto_delete 2h or off"),
    ("admin_maintenance", "Maintenance mode: show status and ON/OFF buttons"),
    ("admin_maintenance_on", "Turn maintenance mode ON"),
    ("admin_maintenance_off", "Turn maintenance mode OFF"),
    ("admin_log_channel", "Show current Log Channel"),
    ("admin_log_set", "Set Log Channel: /admin_log_set @channel"),
    ("admin_log_remove", "Remove the configured Log Channel"),
    ("admin_force_sub", "List force-subscription channels"),
    ("admin_force_add", "Add force-sub: ID/username [Telegram join URL]"),
    ("admin_force_remove", "Remove force-sub channel by ID"),
    ("admin_premium", "Show premium administration commands"),
    ("admin_activate", "Grant plan: /admin_activate pro ID days"),
    ("admin_prices", "Show premium prices"),
    ("admin_set_price", "Set price: /admin_set_price pro 499"),
    ("admin_limits", "Show plan and send-all limits"),
    ("admin_set_limit", "Set limit: /admin_set_limit pro daily 20"),
    ("admin_premium_users", "List active premium users"),
    ("admin_set_expiry", "Set expiry: /admin_set_expiry ID YYYY-MM-DD"),
    ("admin_filters", "List caption/text filters"),
    ("admin_filter_add", "Add filter phrase: /admin_filter_add phrase"),
    ("admin_filter_remove", "Remove filter by key"),
    ("admin_cancel", "Cancel pending admin input"),
    ("admin_url", "Owner only: set owner contact URL"),
    ("activate", "Owner only: /activate user_id pro|pro_max days"),
    ("givepro", "Owner only: /givepro user_id days"),
    ("givepromax", "Owner only: /givepromax user_id days"),
    ("remove_premium", "Owner only: remove a user's premium access"),
    ("request_queue", "Review pending user requests"),
    ("referrals", "Show referral attribution totals"),
]


def build_commands(language="en"):
    descriptions = _LANGUAGES.get(language, _LANGUAGES["en"])
    user = [BotCommand(command, descriptions[i]) for i, (command, _) in enumerate(_BASE)]
    return user + [BotCommand("admin", "Open the admin panel")]


def build_admin_commands(language="en"):
    """Return admin commands (combined with user commands for private admin menus)."""
    descriptions = dict(_ADMIN)
    return [BotCommand(command, descriptions[command]) for command, _ in _ADMIN]


async def install_command_menu(client, config=None):
    """Install localized public commands and admin-only per-user commands."""
    for locale in ("en", "ml", "ta", "hi"):
        await client.set_bot_commands(build_commands(locale), language_code=locale)
    await client.set_bot_commands(build_commands("en"))

    if config is None:
        return
    admin_ids = {int(config.owner_id), *(int(uid) for uid in (config.admin_ids or ())) }
    try:
        from database.admins import list_admins
        admin_ids.update(await list_admins())
    except Exception:
        # Environment-configured owner/admin IDs still receive their menu.
        pass
    for user_id in sorted(admin_ids):
        # BotCommandScopeChatMember resolves the user as an InputPeer; on an
        # empty post-restart peer cache that raises PeerIdInvalid. Warm the
        # user peer first, and isolate failures per admin so one bad/stale
        # admin ID can never abort the remaining menus (or the public ones,
        # which are already installed above).
        try:
            from helpers.peers import ensure_user_peer
            await ensure_user_peer(client, user_id)
        except Exception:
            pass
        scope = BotCommandScopeChatMember(chat_id=user_id, user_id=user_id)
        try:
            for locale in ("en", "ml", "ta", "hi"):
                commands_by_name = {command.command: command for command in build_commands(locale)}
                commands_by_name.update({command.command: command for command in build_admin_commands(locale)})
                await client.set_bot_commands(list(commands_by_name.values()), scope=scope, language_code=locale)
            commands_by_name = {command.command: command for command in build_commands("en")}
            commands_by_name.update({command.command: command for command in build_admin_commands("en")})
            await client.set_bot_commands(list(commands_by_name.values()), scope=scope)
        except Exception as exc:
            log.warning("Admin command menu skipped for user %s (%s)", user_id, type(exc).__name__)
