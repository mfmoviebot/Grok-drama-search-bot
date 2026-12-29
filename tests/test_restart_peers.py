import asyncio
from types import SimpleNamespace

import pytest

from helpers.peers import call_with_peer_warmup, ensure_peer, is_peer_error
from plugins import search


class PeerIdInvalid(Exception):
    pass


class UserNotParticipant(Exception):
    pass


def test_peer_error_detection():
    assert is_peer_error(PeerIdInvalid("PEER_ID_INVALID"))
    assert is_peer_error(PeerIdInvalid("peer not found"))
    assert not is_peer_error(UserNotParticipant("USER_NOT_PARTICIPANT"))
    assert not is_peer_error(RuntimeError("boom"))


def test_warmup_retries_once_after_peer_error():
    calls = {"get_chat": 0, "op": 0}

    class Client:
        async def get_chat(self, chat_id):
            calls["get_chat"] += 1
            return SimpleNamespace(id=chat_id)

        async def op(self):
            calls["op"] += 1
            if calls["op"] == 1:
                raise PeerIdInvalid("PEER_ID_INVALID")
            return "ok"

    client = Client()
    result = asyncio.run(call_with_peer_warmup(client, -100123, client.op))
    assert result == "ok"
    assert calls == {"get_chat": 1, "op": 2}


def test_warmup_does_not_retry_non_peer_errors():
    calls = {"get_chat": 0, "op": 0}

    class Client:
        async def get_chat(self, chat_id):
            calls["get_chat"] += 1
            return SimpleNamespace(id=chat_id)

        async def op(self):
            calls["op"] += 1
            raise UserNotParticipant("USER_NOT_PARTICIPANT")

    client = Client()
    with pytest.raises(UserNotParticipant):
        asyncio.run(call_with_peer_warmup(client, -100123, client.op))
    assert calls == {"get_chat": 0, "op": 1}


def test_ensure_peer_resolves_chat():
    class Client:
        async def get_chat(self, chat_id):
            return SimpleNamespace(id=chat_id, title="Movies")

    chat = asyncio.run(ensure_peer(Client(), -100999))
    assert chat.id == -100999


def test_ensure_peer_prefers_username_over_bare_numeric_id():
    """Bare numeric IDs resolve via channels.GetChannels(access_hash=0),
    which Telegram rejects (ValueError) on a cold cache. A known public
    username resolves successfully and caches a valid peer."""
    calls = []

    class Client:
        async def get_chat(self, chat_id):
            calls.append(chat_id)
            if isinstance(chat_id, int):
                raise ValueError("Cannot get chat with access_hash=0")
            return SimpleNamespace(id=-100999, title="Movies")

    chat = asyncio.run(ensure_peer(Client(), -100999, username="@MoviesHub"))
    assert chat.id == -100999
    assert calls == ["@MoviesHub"]


def test_ensure_peer_falls_back_to_numeric_id():
    calls = []

    class Client:
        async def get_chat(self, chat_id):
            calls.append(chat_id)
            if isinstance(chat_id, str):
                raise ValueError("username not found")
            return SimpleNamespace(id=chat_id)

    chat = asyncio.run(ensure_peer(Client(), -100999, username="gone"))
    assert chat.id == -100999
    assert calls == ["@gone", -100999]


def test_command_menu_survives_one_bad_admin_and_cold_user_cache(monkeypatch):
    """Regression (Render log): one admin whose peer cannot be resolved
    (PeerIdInvalid on an empty post-restart cache) previously aborted the
    whole menu install. Public menus and other admins must still succeed."""
    from database import admins
    from helpers.command_menu import install_command_menu

    async def no_database_admins():
        return set()

    monkeypatch.setattr(admins, "list_admins", no_database_admins)

    class FakeClient:
        def __init__(self):
            self.calls = []
            self.warmed = []

        async def get_chat(self, chat_id):
            self.warmed.append(chat_id)
            if chat_id == 111:  # stale/bad admin ID
                raise PeerIdInvalid("PEER_ID_INVALID")
            return SimpleNamespace(id=chat_id)

        async def set_bot_commands(self, commands, **kwargs):
            scope = kwargs.get("scope")
            if scope is not None and getattr(scope, "user_id", None) == 111:
                raise PeerIdInvalid("PEER_ID_INVALID")
            self.calls.append((commands, kwargs))
            return True

    client = FakeClient()
    config = SimpleNamespace(owner_id=7199304293, admin_ids={111, 123456})
    asyncio.run(install_command_menu(client, config))
    # 5 public calls + 5 scoped calls each for owner and the healthy admin;
    # the bad admin (111) is skipped without aborting the rest.
    assert len(client.calls) == 15
    scoped = [kw for _, kw in client.calls if "scope" in kw]
    assert {kw["scope"].user_id for kw in scoped} == {7199304293, 123456}
    assert 123456 in client.warmed


def test_force_sub_check_recovers_after_restart_peer_miss(monkeypatch):
    """Simulate a cold Pyrogram peer cache: bare-ID check fails once, then
    succeeds after get_chat warms the peer — the joined user must NOT be
    asked to join again."""
    state = {"warmed": False, "member_calls": 0}

    class Store:
        async def get(self, path):
            assert path == "force_sub_channels"
            return {"-100555": {"channel_id": -100555, "title": "Main", "enabled": True}}

    class Client:
        async def get_chat(self, chat_id):
            state["warmed"] = True
            return SimpleNamespace(id=chat_id)

        async def get_chat_member(self, chat_id, user_id):
            state["member_calls"] += 1
            if not state["warmed"]:
                raise PeerIdInvalid("PEER_ID_INVALID")
            return SimpleNamespace(status="member")

    monkeypatch.setattr(search, "store", Store())
    missing = asyncio.run(search._unjoined_force_channels(Client(), 55))
    assert missing == []
    assert state["member_calls"] == 2
    assert state["warmed"] is True


def test_force_sub_check_still_blocks_genuine_non_member(monkeypatch):
    class Store:
        async def get(self, path):
            return {"-100555": {"channel_id": -100555, "title": "Main", "enabled": True}}

    class Client:
        async def get_chat(self, chat_id):
            return SimpleNamespace(id=chat_id)

        async def get_chat_member(self, chat_id, user_id):
            raise UserNotParticipant("USER_NOT_PARTICIPANT")

    monkeypatch.setattr(search, "store", Store())
    missing = asyncio.run(search._unjoined_force_channels(Client(), 55))
    assert len(missing) == 1
    assert missing[0][0] == "-100555"
    assert "_check_error" not in missing[0][1]


def test_start_from_link_recovers_after_peer_miss(monkeypatch):
    """Message-link indexing must not say 'could not access' just because
    the peer cache is cold after a restart."""
    from plugins import history_scanner

    state = {"warmed": False, "get_messages_calls": 0}
    replies = []

    class Client:
        async def get_chat(self, reference):
            state["warmed"] = True
            return SimpleNamespace(id=-1001234567890, title="Archive")

        async def get_messages(self, chat_id, message_id):
            state["get_messages_calls"] += 1
            if not state["warmed"]:
                raise PeerIdInvalid("PEER_ID_INVALID")
            return SimpleNamespace(id=message_id, empty=False)

    class Message:
        from_user = SimpleNamespace(id=55)
        chat = SimpleNamespace(type="private")

        async def reply_text(self, text, **kwargs):
            replies.append((text, kwargs.get("reply_markup")))

    async def fake_admin(uid, owner_id, admin_ids=None):
        return True

    async def fake_send_log(client, text):
        return None

    monkeypatch.setattr(history_scanner, "has_admin_access", fake_admin)
    monkeypatch.setattr(history_scanner, "send_log", fake_send_log)
    app = FakeApp()
    # register() closes over `app` for get_chat/get_messages; give FakeApp
    # the same peer behaviour as the fake client (cold cache -> warm on get_chat).
    async def fake_get_chat(reference):
        state["warmed"] = True
        return SimpleNamespace(id=-1001234567890, title="Archive")

    async def fake_get_messages(chat_id, message_id):
        state["get_messages_calls"] += 1
        if not state["warmed"]:
            raise PeerIdInvalid("PEER_ID_INVALID")
        return SimpleNamespace(id=message_id, empty=False)

    app.get_chat = fake_get_chat
    app.get_messages = fake_get_messages
    history_scanner.register(app, SimpleNamespace(owner_id=100, admin_ids={55}))
    handlers = {fn.__name__: fn for _, fn in app.message_handlers}
    message = Message()
    message.text = "https://t.me/c/1234567890/134721"
    replies.clear()
    state["warmed"] = False
    state["get_messages_calls"] = 0
    # get_chat inside start_from_link warms the peer; get_messages must succeed.
    with pytest.raises(Exception):
        asyncio.run(handlers["message_link_index"](Client(), message))
    assert replies, "expected a reply"
    text, markup = replies[0]
    assert "Start indexing" in text
    assert markup is not None
    assert state["get_messages_calls"] >= 1


class FakeApp:
    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []

    def on_message(self, _filters=None, group=0):
        def decorate(fn):
            self.message_handlers.append((group, fn))
            return fn

        return decorate

    def on_callback_query(self, _filters=None, group=0):
        def decorate(fn):
            self.callback_handlers.append((group, fn))
            return fn

        return decorate
