import asyncio
from types import SimpleNamespace

import pytest

from helpers import auto_delete
from helpers.auto_delete import parse_delete_after


def test_auto_delete_duration_parser_and_limit():
    assert parse_delete_after("off") is None
    assert parse_delete_after("30m") == 1800
    assert parse_delete_after("2h") == 7200
    assert parse_delete_after("1d") == 86400
    with pytest.raises(ValueError):
        parse_delete_after("49h")
    with pytest.raises(ValueError):
        parse_delete_after("tomorrow")


def test_sent_and_edited_text_messages_are_deleted_after_ten_seconds(monkeypatch):
    writes = []

    class Store:
        async def set(self, path, value):
            writes.append((path, value))

    class Client:
        async def send_message(self, chat_id, text, **_kwargs):
            return SimpleNamespace(text=text, chat=SimpleNamespace(id=chat_id), id=100)

        async def edit_message_text(self, chat_id, message_id, text, **_kwargs):
            return SimpleNamespace(text=text, chat=SimpleNamespace(id=chat_id), id=message_id)

    monkeypatch.setattr(auto_delete, "store", Store())
    monkeypatch.setattr(auto_delete.time, "time", lambda: 1_000)
    client = Client()
    auto_delete.install_ephemeral_message_deletion(client)

    async def exercise():
        await client.send_message(12345, "A temporary reply")
        await client.edit_message_text(12345, 100, "An updated temporary reply")

    asyncio.run(exercise())

    assert [path for path, _value in writes] == [
        "scheduled_deletions/temporary_12345_100",
        "scheduled_deletions/temporary_12345_100",
    ]
    assert [value["delete_at"] for _path, value in writes] == [1_010, 1_010]


def test_start_and_admin_messages_are_excluded_from_text_deletion(monkeypatch):
    writes = []

    class Store:
        async def set(self, path, value):
            writes.append((path, value))

    class Client:
        async def send_message(self, chat_id, text, **_kwargs):
            return SimpleNamespace(text=text, chat=SimpleNamespace(id=chat_id), id=100 + chat_id)

        async def edit_message_text(self, chat_id, message_id, text, **_kwargs):
            return SimpleNamespace(text=text, chat=SimpleNamespace(id=chat_id), id=message_id)

    monkeypatch.setattr(auto_delete, "store", Store())
    client = Client()
    auto_delete.install_ephemeral_message_deletion(client, exclude_chat_ids={12345})

    async def exercise():
        await client.send_message(12345, "Admin panel reply")
        client._ephemeral_message_excluded_chat_ids.add(-100555)
        await client.send_message(-100555, "Admin group reply")
        with auto_delete.preserve_ephemeral_messages():
            start_message = await client.send_message(456, "Start welcome menu")
            await client.edit_message_text(456, start_message.id, "Language saved")
        await client.send_message(456, "Ordinary temporary reply")

    asyncio.run(exercise())

    assert [path for path, _value in writes] == ["scheduled_deletions/temporary_456_556"]


def test_delivery_uses_requesters_private_chat(monkeypatch):
    from plugins import search

    sent_to = []
    class Store:
        async def get(self, path):
            return None
        async def push(self, path, value):
            return "key"
        async def update(self, path, value):
            return None

    class Client:
        async def send_cached_media(self, chat_id, file_id, **kwargs):
            sent_to.append(chat_id)
            return SimpleNamespace(document=object(), video=None, audio=None, chat=SimpleNamespace(id=chat_id), id=987)

    monkeypatch.setattr(search, "store", Store())
    monkeypatch.setattr(search, "get_user", lambda uid: _async_value({}))
    monkeypatch.setattr(search, "_limit_for", lambda uid: _async_value(("FREE", None)))
    monkeypatch.setattr(search, "_reserve_delivery", lambda uid, limit: _async_value(({}, True)))
    monkeypatch.setattr(search, "_undo_delivery", lambda uid: _async_value(None))
    monkeypatch.setattr(search, "get_text_filters", lambda store: _async_value([]))
    query = SimpleNamespace(from_user=SimpleNamespace(id=12345), message=SimpleNamespace(chat=SimpleNamespace(id=-100888)))
    ok, status = asyncio.run(search._deliver(Client(), query, {"file_unique_id": "f1", "file_id": "cached-file"}))
    assert ok is True
    assert status == "Sent"
    assert sent_to == [12345]


def test_deletion_worker_deletes_due_delivered_file(monkeypatch):
    deleted = []
    removed_jobs = []

    class Store:
        async def get(self, path):
            assert path == "scheduled_deletions"
            return {"job-1": {"chat_id": 12345, "message_id": 987, "delete_at": int(auto_delete.time.time()) - 1}}

        async def delete(self, path):
            removed_jobs.append(path)

    class Client:
        async def delete_messages(self, chat_id, message_id):
            deleted.append((chat_id, message_id))

    class StopAfterOnePass:
        checks = 0

        def is_set(self):
            self.checks += 1
            return self.checks > 1

        async def wait(self):
            return None

    monkeypatch.setattr(auto_delete, "store", Store())
    asyncio.run(auto_delete.deletion_worker(Client(), StopAfterOnePass(), interval=0))

    assert deleted == [(12345, 987)]
    assert removed_jobs == ["scheduled_deletions/job-1"]


async def _async_value(value):
    return value
