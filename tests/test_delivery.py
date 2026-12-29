import asyncio
from types import SimpleNamespace

from plugins import search


class Store:
    def __init__(self):
        self.pushed = []
        self.updated = []

    async def push(self, path, value):
        self.pushed.append((path, value))

    async def update(self, path, value):
        self.updated.append((path, value))


class Query:
    from_user = SimpleNamespace(id=123)
    message = SimpleNamespace(chat=SimpleNamespace(id=123))


def setup_delivery(monkeypatch):
    store = Store()
    undone = []
    monkeypatch.setattr(search, "store", store)
    monkeypatch.setattr(search, "get_user", _async_value({}))
    monkeypatch.setattr(search, "_limit_for", _async_value(("FREE", 10)))
    monkeypatch.setattr(search, "_reserve_delivery", _async_value(({}, True)))
    monkeypatch.setattr(search, "_undo_delivery", _async_append(undone))
    monkeypatch.setattr(search, "get_text_filters", _async_value([]))
    monkeypatch.setattr(search, "remove_filtered_text", lambda text, _filters: text or "")
    return store, undone


def _async_value(value):
    async def inner(*_args, **_kwargs):
        return value
    return inner


def _async_append(target):
    async def inner(*args, **_kwargs):
        target.append(args)
    return inner


def test_delivery_uses_cached_file_id_and_validates_real_media(monkeypatch):
    store, undone = setup_delivery(monkeypatch)
    calls = []

    class Client:
        async def copy_message(self, *_args, **_kwargs):
            raise AssertionError("valid cached media should be tried before source copying")

        async def send_cached_media(self, chat_id, file_id, **kwargs):
            calls.append((chat_id, file_id, kwargs))
            return SimpleNamespace(document=object(), video=None, audio=None)

    record = {"file_unique_id": "uid", "file_id": "cached-id"}
    ok, text = asyncio.run(search._deliver(Client(), Query(), record))

    assert (ok, text) == (True, "Sent")
    assert calls and calls[0][1] == "cached-id"
    assert len(store.pushed) == 2
    assert not undone


def test_delivery_schedules_media_for_admin_configured_auto_delete(monkeypatch):
    scheduled = []
    notices = []

    class Store:
        async def get(self, path):
            assert path == "settings/auto_delete_seconds"
            return 300

        async def push(self, _path, _value):
            return "stored"

    class Client:
        async def send_cached_media(self, chat_id, _file_id, **_kwargs):
            return SimpleNamespace(document=object(), video=None, audio=None, chat=SimpleNamespace(id=chat_id), id=789)

        async def send_message(self, chat_id, text, **_kwargs):
            notices.append((chat_id, text))
            return SimpleNamespace(text=text, chat=SimpleNamespace(id=chat_id), id=790)

    async def schedule(message, delay):
        scheduled.append((message, delay))

    monkeypatch.setattr(search, "store", Store())
    monkeypatch.setattr(search, "get_user", _async_value({}))
    monkeypatch.setattr(search, "_limit_for", _async_value(("FREE", 10)))
    monkeypatch.setattr(search, "_reserve_delivery", _async_value(({}, True)))
    monkeypatch.setattr(search, "_undo_delivery", _async_append([]))
    monkeypatch.setattr(search, "get_text_filters", _async_value([]))
    monkeypatch.setattr(search, "remove_filtered_text", lambda text, _filters: text or "")
    monkeypatch.setattr(search, "schedule_message", schedule)

    ok, status = asyncio.run(search._deliver(Client(), Query(), {"file_unique_id": "f1", "file_id": "media-id"}))

    assert (ok, status) == (True, "Sent")
    assert len(scheduled) == 1
    assert scheduled[0][0].id == 789
    assert scheduled[0][1] == 300
    assert notices == [(123, "This file will be automatically deleted after 5 minutes.")]


def test_delivery_filters_existing_caption_without_adding_generated_caption(monkeypatch):
    store, undone = setup_delivery(monkeypatch)
    delivered_captions = []
    monkeypatch.setattr(search, "get_text_filters", _async_value(["PRIVATE WORD"]))
    monkeypatch.setattr(
        search,
        "remove_filtered_text",
        lambda text, filters: str(text or "").replace("PRIVATE WORD", "").strip(),
    )

    class Client:
        async def send_cached_media(self, _chat_id, _file_id, **kwargs):
            delivered_captions.append(kwargs["caption"])
            return SimpleNamespace(document=object(), video=None, audio=None)

    record = {
        "file_unique_id": "uid",
        "file_id": "cached-id",
        "series_name": "Generated title S01E01",
        "caption": "Original caption PRIVATE WORD",
    }
    ok, text = asyncio.run(search._deliver(Client(), Query(), record))

    assert (ok, text) == (True, "Sent")
    assert delivered_captions == ["Original caption"]
    assert not undone


def test_delivery_does_not_claim_success_when_both_methods_return_no_media(monkeypatch):
    store, undone = setup_delivery(monkeypatch)

    class Client:
        async def send_cached_media(self, *_args, **_kwargs):
            return None

        async def copy_message(self, *_args, **_kwargs):
            return None  # Pyrogram can return None after logging an empty-copy warning.

    record = {"file_unique_id": "uid", "file_id": "cached", "source_channel_id": -1001, "source_message_id": 10}
    ok, _ = asyncio.run(search._deliver(Client(), Query(), record))

    assert not ok
    assert undone == [(123,)]
    assert not store.pushed


def test_delivery_does_not_report_success_when_copy_is_empty_and_no_file_id(monkeypatch):
    store, undone = setup_delivery(monkeypatch)

    class Client:
        async def copy_message(self, *_args, **_kwargs):
            return None

        async def send_cached_media(self, *_args, **_kwargs):
            raise AssertionError("fallback must not run without a cached file ID")

    record = {"file_unique_id": "uid", "source_channel_id": -1001, "source_message_id": 10}
    ok, text = asyncio.run(search._deliver(Client(), Query(), record))

    assert not ok
    assert "could not access" in text
    assert undone == [(123,)]
    assert not store.pushed
