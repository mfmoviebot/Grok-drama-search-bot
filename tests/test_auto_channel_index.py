import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from plugins import channel_index


class Store:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.saved = []

    async def get(self, path):
        assert path == "database_channels"
        return {"-1009": {"enabled": self.enabled, "title": "Drama DB"}}

    async def set(self, path, value):
        self.saved.append((path, value))


def test_new_database_channel_posts_are_persisted_automatically(monkeypatch):
    persisted = []
    async def save(uid, record, persistence=None):
        persisted.append((uid, record, persistence))
        return True
    monkeypatch.setattr(channel_index, "index_file", save)
    store = Store()
    media = SimpleNamespace(file_unique_id="unique123", file_id="telegram-file", file_size=132_090_000,
                            file_name="Merry Berry Love S01E12 1080p.mkv", mime_type="video/x-matroska")
    message = SimpleNamespace(chat=SimpleNamespace(id=-1009, title="Drama DB"), id=51,
                              date=datetime.now(timezone.utc), caption="Original caption PRIVATE WORD",
                              document=media, video=None, audio=None)

    assert asyncio.run(channel_index.index_channel_message(message, persistence=store)) is True
    uid, record, used_store = persisted[0]
    assert uid == "unique123"
    assert used_store is store
    assert record["file_size"] == media.file_size
    assert record["caption"] == message.caption
    assert record["series_name"] == "Merry Berry Love"
    assert record["season"] == 1 and record["episode"] == 12


def test_disabled_or_unconfigured_channel_is_not_indexed(monkeypatch):
    async def unexpected(*args, **kwargs):
        raise AssertionError("disabled channels must not be indexed")
    monkeypatch.setattr(channel_index, "index_file", unexpected)
    media = SimpleNamespace(file_unique_id="u", file_id="f", file_size=1, file_name="Film.mp4")
    message = SimpleNamespace(chat=SimpleNamespace(id=-1009, title="DB"), id=1, document=media, video=None, audio=None)
    assert asyncio.run(channel_index.index_channel_message(message, persistence=Store(enabled=False))) is False


def test_caption_only_upload_gets_searchable_title(monkeypatch):
    persisted = []

    async def save(uid, record, persistence=None):
        persisted.append(record)
        return True

    monkeypatch.setattr(channel_index, "index_file", save)
    media = SimpleNamespace(file_unique_id="caption-uid", file_id="opaque-file-id", file_size=42,
                            file_name=None, mime_type="video/mp4")
    message = SimpleNamespace(chat=SimpleNamespace(id=-1009, title="Drama DB"), id=52,
                              caption="Blue Lock S01E12 1080p\nShared by MF", document=None,
                              video=media, audio=None)

    assert asyncio.run(channel_index.index_channel_message(message, persistence=Store())) is True
    assert persisted[0]["series_name"] == "Blue Lock"
    assert persisted[0]["season"] == 1 and persisted[0]["episode"] == 12
    assert persisted[0]["original_filename"] == "Blue Lock S01E12 1080p"


def test_channel_index_handler_runs_before_text_search_group():
    registrations = []

    class FakeApp:
        def on_message(self, *filters, group=0):
            def register(handler):
                registrations.append((group, handler))
                return handler
            return register

    channel_index.register(FakeApp())
    assert len(registrations) == 1
    assert registrations[0][0] < 0


def test_handler_accepts_supergroup_database_channels(monkeypatch):
    """A database channel configured as a supergroup must still be indexed.

    Pyrogram's filters.channel only matches broadcast CHANNEL chats, so a
    SUPERGROUP database channel previously never reached the indexer and its
    files were silently never saved ("not found" in search).
    """
    from pyrogram import filters as pyro_filters

    persisted = []

    async def save(uid, record, persistence=None):
        persisted.append(record)
        return True

    monkeypatch.setattr(channel_index, "index_file", save)
    media = SimpleNamespace(file_unique_id="sg-uid", file_id="f", file_size=10,
                            file_name="Film S01E01 720p.mkv")
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-1009, title="DB SG", type="ChatType.SUPERGROUP"),
        id=7, date=datetime.now(timezone.utc), caption="",
        document=media, video=None, audio=None)

    assert asyncio.run(channel_index.index_channel_message(message, persistence=Store())) is True
    assert persisted and persisted[0]["series_name"] == "Film"

    # The registered filter must accept supergroup chats, not just channels.
    registrations = []

    class FakeApp:
        def on_message(self, *flts, group=0):
            def register(handler):
                registrations.append((flts, group, handler))
                return handler
            return register

    channel_index.register(FakeApp())
    flts, group, handler = registrations[0]
    assert group == -3
    combined = flts[0]
    assert asyncio.run(combined(None, SimpleNamespace(
        chat=SimpleNamespace(type=__import__("pyrogram").enums.ChatType.SUPERGROUP)))) is True
    assert asyncio.run(combined(None, SimpleNamespace(
        chat=SimpleNamespace(type=__import__("pyrogram").enums.ChatType.CHANNEL)))) is True
    assert asyncio.run(combined(None, SimpleNamespace(
        chat=SimpleNamespace(type=__import__("pyrogram").enums.ChatType.PRIVATE)))) is False


def test_indexing_failure_is_logged_not_silent(monkeypatch):
    """A failed save must surface in the log channel, not vanish silently."""
    sent = []

    async def boom(uid, record, persistence=None):
        raise RuntimeError("MongoDB down")

    async def fake_send_log(client, text):
        sent.append(text)

    monkeypatch.setattr(channel_index, "index_file", boom)
    monkeypatch.setattr(channel_index, "send_log", fake_send_log)
    registrations = []

    class FakeApp:
        def on_message(self, *flts, group=0):
            def register(handler):
                registrations.append(handler)
                return handler
            return register

    channel_index.register(FakeApp())
    handler = registrations[0]
    media = SimpleNamespace(file_unique_id="u1", file_id="f1", file_size=1, file_name="Film.mp4")
    message = SimpleNamespace(chat=SimpleNamespace(id=-1009, title="DB"), id=9,
                              date=datetime.now(timezone.utc), caption="",
                              document=media, video=None, audio=None)
    # index_channel_message uses the module store by default in the handler;
    # patch the store lookup so the configured channel is found.
    class _Store:
        async def get(self, path):
            return {"-1009": {"enabled": True, "title": "DB"}}
        async def set(self, path, value):
            pass
    monkeypatch.setattr(channel_index, "store", _Store())
    asyncio.run(handler(None, message))
    assert sent and "FAILED" in sent[0]
