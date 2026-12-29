import asyncio

from types import SimpleNamespace

from helpers.command_menu import build_admin_commands, build_commands, install_command_menu


def test_public_command_menu_contains_user_commands_only():
    expected = {
        "start", "menu", "help", "about", "myplan", "mystats", "history", "searchhistory",
        "clearhistory", "recent", "language", "plans", "premium", "request", "myrequests", "referral",
    }
    for locale in ("en", "ml", "ta", "hi"):
        commands = build_commands(locale)
        assert {command.command for command in commands} == expected
        assert all(command.description and len(command.description) <= 256 for command in commands)
        assert all(len(command.command) <= 32 for command in commands)
        assert "admin" not in {command.command for command in commands}


def test_admin_command_menu_contains_admin_and_owner_management_actions():
    names = {command.command for command in build_admin_commands(is_owner=True)}
    assert all(command.description and len(command.description) <= 256 for command in build_admin_commands())
    assert all(len(command.command) <= 32 for command in build_admin_commands())
    assert "admin_add" not in {command.command for command in build_admin_commands(is_owner=False)}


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
            assert "admin" in {command.command for command in commands}
            if kwargs["scope"].user_id == config.owner_id:
                assert "admin_add" in {command.command for command in commands}
            else:
                assert "admin_add" not in {command.command for command in commands}
