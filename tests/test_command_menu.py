import asyncio

from types import SimpleNamespace

from helpers.command_menu import build_admin_commands, build_commands, install_command_menu


def test_command_menu_contains_supported_user_and_admin_commands_in_all_languages():
    expected = {
        "start", "menu", "help", "about", "myplan", "mystats", "history", "language", "premium",
        "request", "myrequests", "recent", "referral", "admin",
    }
    lists = [build_commands(locale) for locale in ("en", "ml", "ta", "hi")]
    for commands in lists:
        assert {command.command for command in commands} == expected
        assert len(commands) == len(expected)
        assert all(command.description and len(command.description) <= 256 for command in commands)
        assert all(len(command.command) <= 32 for command in commands)


def test_admin_command_menu_contains_admin_and_indexing_actions():
    names = {command.command for command in build_admin_commands()}
    expected = {
        "admin", "addchannel", "channels", "listchannels", "history", "save_db", "history_status", "history_cancel", "history_resume", "history_logs",
        "admin_status", "admin_indexing", "admin_channels", "admin_addchannel", "admin_channel_enable",
        "admin_channel_disable", "admin_channel_remove", "admin_db_settings", "admin_db_clear", "admin_db_delete",
        "admin_bot_settings", "admin_auto_delete", "admin_log_channel", "admin_log_set", "admin_log_remove",
        "admin_maintenance", "admin_maintenance_on", "admin_maintenance_off",
        "admin_force_sub", "admin_force_add", "admin_force_remove", "admin_premium", "admin_activate", "admin_prices",
        "admin_set_price", "admin_limits", "admin_set_limit", "admin_premium_users", "admin_set_expiry",
        "admin_filters", "admin_filter_add", "admin_filter_remove", "admin_cancel", "admin_url", "activate",
        "givepro", "givepromax", "remove_premium", "request_queue", "referrals",
    }
    assert names == expected
    assert all(command.description and len(command.description) <= 256 for command in build_admin_commands())
    assert all(len(command.command) <= 32 for command in build_admin_commands())
    add_force_sub = next(command for command in build_admin_commands() if command.command == "admin_force_add")
    assert "join URL" in add_force_sub.description


def test_installer_sets_default_and_four_localized_menus():
    class FakeClient:
        def __init__(self):
            self.calls = []

        async def set_bot_commands(self, commands, **kwargs):
            self.calls.append((commands, kwargs))
            return True

    client = FakeClient()
    asyncio.run(install_command_menu(client))
    assert len(client.calls) == 5
    assert client.calls[0][1] == {"language_code": "en"}
    assert client.calls[1][1] == {"language_code": "ml"}
    assert client.calls[2][1] == {"language_code": "ta"}
    assert client.calls[3][1] == {"language_code": "hi"}
    assert client.calls[4][1] == {}
    assert client.calls[0][0][0].command == "start"


def test_installer_adds_admin_menu_only_to_configured_admin_users(monkeypatch):
    from database import admins

    async def no_database_admins():
        return set()

    monkeypatch.setattr(admins, "list_admins", no_database_admins)

    class FakeClient:
        def __init__(self):
            self.calls = []

        async def set_bot_commands(self, commands, **kwargs):
            self.calls.append((commands, kwargs))

    client = FakeClient()
    config = SimpleNamespace(owner_id=7199304293, admin_ids={123456})
    asyncio.run(install_command_menu(client, config))
    assert len(client.calls) == 15
    scoped_calls = [kwargs for _, kwargs in client.calls if "scope" in kwargs]
    assert len(scoped_calls) == 10
    assert {call["scope"].user_id for call in scoped_calls} == {7199304293, 123456}
    for commands, kwargs in client.calls:
        if "scope" in kwargs:
            assert "history_status" in {command.command for command in commands}
