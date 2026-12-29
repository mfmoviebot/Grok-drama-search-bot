"""Telegram command menus: public user commands and private admin commands."""
import logging
from pyrogram.types import BotCommand, BotCommandScopeChatMember

log = logging.getLogger(__name__)

_USER = [
    ('start', 'Start the bot / open the main menu'),
    ('menu', 'Open the main menu'),
    ('help', 'Show user help and commands'),
    ('about', 'About Grok Drama Search Bot'),
    ('myplan', 'View your plan, limits and expiry'),
    ('mystats', 'View your search and delivery statistics'),
    ('history', 'View your recent search history'),
    ('searchhistory', 'View your recent search history'),
    ('clearhistory', 'Clear your search history'),
    ('recent', 'View recently selected drama titles'),
    ('language', 'Choose English, Malayalam, Tamil or Hindi'),
    ('plans', 'View available premium plans'),
    ('premium', 'View available premium plans'),
    ('request', 'Request a drama title'),
    ('myrequests', 'View your drama requests'),
    ('referral', 'Get your referral link and count'),
]

_ADMIN = [
    ('admin', 'Open the admin dashboard'),
    ('addchannel', 'Add a database channel: /addchannel @channel'),
    ('channels', 'List database channels'),
    ('listchannels', 'List database channels'),
    ('history', 'Admin: scan channel history'),
    ('save_db', 'Start indexing a registered database channel'),
    ('history_status', 'Show channel indexing progress'),
    ('history_cancel', 'Cancel a channel history scan'),
    ('history_resume', 'Resume a channel history scan'),
    ('history_logs', 'Show recent channel scan logs'),
    ('admin_status', 'Show users, files, searches and deliveries'),
    ('admin_health', 'Show CPU, RAM, uptime and database health'),
    ('admin_indexing', 'Show indexing dashboard and failures'),
    ('admin_retry_index', 'Retry failed file indexing jobs'),
    ('admin_channels', 'List configured database channels'),
    ('admin_addchannel', 'Add channel: /admin_addchannel @channel'),
    ('admin_channel_enable', 'Enable channel: /admin_channel_enable ID'),
    ('admin_channel_disable', 'Disable channel: /admin_channel_disable ID'),
    ('admin_channel_remove', 'Remove channel: /admin_channel_remove ID'),
    ('admin_db_settings', 'Show database maintenance commands'),
    ('admin_db_clear', 'Clear indexed files; confirmation required'),
    ('admin_db_delete', 'Find indexed files to delete'),
    ('admin_bot_settings', 'Show bot settings'),
    ('admin_auto_delete', 'Set file auto-delete duration'),
    ('admin_maintenance', 'Show maintenance mode'),
    ('admin_maintenance_on', 'Enable maintenance mode'),
    ('admin_maintenance_off', 'Disable maintenance mode'),
    ('admin_log_channel', 'Show log channel settings'),
    ('admin_log_set', 'Set log channel: /admin_log_set @channel'),
    ('admin_log_remove', 'Remove configured log channel'),
    ('admin_force_sub', 'List force-subscription channels'),
    ('admin_force_add', 'Add a force-subscription channel'),
    ('admin_force_remove', 'Remove a force-subscription channel'),
    ('admin_premium', 'Show premium administration commands'),
    ('admin_activate', 'Grant PRO or ULTRA plan to a user'),
    ('admin_prices', 'Show premium plan prices'),
    ('admin_set_price', 'Set PRO or ULTRA price'),
    ('admin_limits', 'Show FREE, PRO and ULTRA limits'),
    ('admin_set_limit', 'Set daily or Send All limit'),
    ('admin_premium_users', 'List active premium users'),
    ('admin_set_expiry', 'Update premium expiry date'),
    ('admin_filters', 'List text filters'),
    ('admin_filter_add', 'Add a text filter phrase'),
    ('admin_filter_remove', 'Remove a text filter'),
    ('admin_cancel', 'Cancel a pending admin action'),
    ('request_queue', 'Review pending drama requests'),
    ('referrals', 'Show referral statistics'),
]

_OWNER = [
    ('admin_add', 'Owner only: add an admin by Telegram user ID'),
    ('admin_remove', 'Owner only: remove an admin by Telegram user ID'),
    ('admin_list', 'Owner only: list registered admins'),
    ('admin_url', 'Owner only: set premium contact URL'),
    ('activate', 'Owner only: activate a plan for a user'),
    ('givepro', 'Owner only: grant PRO to a user'),
    ('givepromax', 'Owner only: legacy ULTRA grant alias'),
    ('remove_premium', 'Owner only: remove a user premium plan'),
]


def build_commands(language='en'):
    """Public commands only. Admin commands are never exposed globally."""
    return [BotCommand(command, description) for command, description in _USER]


def build_admin_commands(is_owner=True):
    rows = list(_ADMIN) + (list(_OWNER) if is_owner else [])
    # Keep the first occurrence of each command, preserving its order.
    seen, result = set(), []
    for command, description in rows:
        if command not in seen:
            seen.add(command)
            result.append(BotCommand(command, description))
    return result


def _combined_admin_commands(is_owner=False, language='en'):
    rows = build_commands(language) + build_admin_commands(is_owner=is_owner)
    seen, result = set(), []
    for command in rows:
        if command.command not in seen:
            seen.add(command.command)
            result.append(command)
    return result


async def install_command_menu(client, config=None):
    """Install public commands and isolated private command scopes for admins."""
    for locale in ("en", "ml", "ta", "hi"):
        await client.set_bot_commands(build_commands(locale), language_code=locale)
    await client.set_bot_commands(build_commands())
    if config is None:
        return
    admin_ids = {int(config.owner_id), *(int(uid) for uid in (config.admin_ids or ())) }
    try:
        from database.admins import list_admins
        admin_ids.update(await list_admins())
    except Exception as exc:
        log.warning('Admin registry lookup failed while installing command menus (%s)', type(exc).__name__)
    for user_id in sorted(admin_ids):
        try:
            from helpers.peers import ensure_user_peer
            await ensure_user_peer(client, user_id)
        except Exception:
            pass
        scope = BotCommandScopeChatMember(chat_id=user_id, user_id=user_id)
        try:
            for locale in ("en", "ml", "ta", "hi"):
                commands = _combined_admin_commands(is_owner=(user_id == int(config.owner_id)), language=locale)
                await client.set_bot_commands(commands, scope=scope, language_code=locale)
            commands = _combined_admin_commands(is_owner=(user_id == int(config.owner_id)))
            await client.set_bot_commands(commands, scope=scope)
        except Exception as exc:
            log.warning('Admin command menu skipped for user %s (%s)', user_id, type(exc).__name__)
