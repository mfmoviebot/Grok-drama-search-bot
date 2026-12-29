from helpers.search import rank
import asyncio
from types import SimpleNamespace

from plugins import search


def test_rank_partial():
    got=rank("breaking bad",{"a":{"title":"Breaking Bad"},"b":{"title":"Some Film"}})
    assert got and got[0]["id"]=="a"


def test_rank_matches_full_metadata_not_only_clean_title():
    got = rank("Ray gunn", {
        "a": {"movie_title": "Ray Gunn", "original_filename": "@GM_MOVIEHUB_Ray_gunn_1080p.mkv", "search_text": "gm moviehub ray gunn 1080p moviehubowner"},
        "b": {"movie_title": "Other Film", "search_text": "other film unrelated caption"},
    })
    assert got and got[0]["id"] == "a"


def _assert_google_not_found_response(query, response):
    text = response["text"]
    markup = response["reply_markup"]
    parse_mode = response["parse_mode"]
    assert query in text
    assert "not found" in text
    assert "check the spelling" in text.lower()
    assert "special characters" in text.lower()
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert len(buttons) == 1
    assert buttons[0].text == "Search on Google"
    assert buttons[0].url.startswith("https://www.google.com/search?q=")
    from pyrogram.enums import ParseMode
    assert parse_mode == ParseMode.DISABLED


def test_not_found_pm_search_shows_google_button(monkeypatch):
    query = "A:B_Test!"
    response = {}

    class Status:
        async def edit_text(self, text, **kwargs):
            response.update(text=text, reply_markup=kwargs.get("reply_markup"),
                            parse_mode=kwargs.get("parse_mode"))
            return response

    class Message:
        from_user = SimpleNamespace(id=77)

        async def reply_text(self, text, **kwargs):
            return Status()

    class Store:
        async def push(self, path, value):
            return "search-key"

    async def empty_candidates(_query, metrics=None):
        return {}

    async def touch(_user):
        return None

    monkeypatch.setattr(search, "store", Store())
    monkeypatch.setattr(search, "_cached_candidates", empty_candidates)
    monkeypatch.setattr(search, "touch_user", touch)
    asyncio.run(search.deliver_search_in_pm(None, Message(), query))

    _assert_google_not_found_response(query, response)
    assert "A%3AB_Test%21" in response["reply_markup"].inline_keyboard[0][0].url


def test_direct_private_search_shows_google_button(monkeypatch):
    query = "Unknown/Series"
    response = {}

    class Status:
        async def edit_text(self, text, **kwargs):
            response.update(text=text, reply_markup=kwargs.get("reply_markup"),
                            parse_mode=kwargs.get("parse_mode"))
            return response

    class Message:
        text = query
        from_user = SimpleNamespace(id=88)
        chat = SimpleNamespace(type="private")

        async def reply_text(self, text, **kwargs):
            return Status()

    class Store:
        async def push(self, path, value):
            return "search-key"

    class App:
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

    async def empty_candidates(_query, metrics=None):
        return {}

    async def touch(_user):
        return None

    monkeypatch.setattr(search, "store", Store())
    monkeypatch.setattr(search, "_cached_candidates", empty_candidates)
    monkeypatch.setattr(search, "touch_user", touch)
    app = App()
    search.register(app)
    handler = next(fn for _, fn in app.message_handlers if fn.__name__ == "search_titles")
    asyncio.run(handler(app, Message()))

    _assert_google_not_found_response(query, response)
    assert "Unknown%2FSeries" in response["reply_markup"].inline_keyboard[0][0].url


def test_one_hundred_concurrent_same_title_searches_share_one_lookup(monkeypatch):
    calls = 0

    async def fake_lookup(query, limit=100):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return {"uid": {"file_unique_id": "uid", "movie_title": query}}

    async def run():
        search.cache.invalidate()
        search._CACHE_INFLIGHT.clear()
        monkeypatch.setattr(search, "find_title_candidates", fake_lookup)
        metrics = [{"cache_hit": False, "coalesced": False, "database_ms": 0.0} for _ in range(100)]
        results = await asyncio.gather(*(
            search._cached_candidates("Breaking.Bad", metrics[i]) for i in range(100)
        ))
        return results, metrics

    results, metrics = asyncio.run(run())
    assert calls == 1
    assert all(result["uid"]["movie_title"] == "Breaking.Bad" for result in results)
    assert sum(item["coalesced"] for item in metrics) == 99
    assert sum(item["cache_hit"] for item in metrics) == 0
