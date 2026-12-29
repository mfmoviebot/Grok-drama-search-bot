import asyncio
import time
import pytest
from database import files
from helpers.search import search


class FakeRef:
    def __init__(self, db, path):
        self.db, self.path = db, path
        self.start = None
        self.limit = None
    def order_by_key(self): return self
    def start_at(self, value): self.start = value; return self
    def limit_to_first(self, value): self.limit = value; return self
    def get(self):
        self.db.query_args.append((self.path, self.start, self.limit))
        branch = self.db.data.get(self.path, {})
        keys = sorted(k for k in branch if self.start is None or k >= self.start)
        return {k: branch[k] for k in keys[:self.limit]}


class FakeStore:
    def __init__(self): self.data = {}; self.claimed = False; self.query_args = []
    def ref(self, path): return FakeRef(self, path)
    async def transaction(self, path, fn):
        old = self.data.get(path)
        new = fn(old)
        if self.claimed and path.startswith("file_unique_ids/"):
            return old
        self.claimed = True
        self.data[path] = new
        return new
    async def update(self, path, values):
        for key, value in values.items(): self.data[key] = value


def test_index_file_persists_lookup_and_is_idempotent(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(files, "store", fake)
    record = {"classification": "movie", "movie_title": "A Good Film", "file_id": "f", "file_size": 123456, "caption": "A description", "source_channel_id": -100123, "source_message_id": 456}
    assert asyncio.run(files.index_file("uid", record)) is True
    assert asyncio.run(files.index_file("uid", record)) is False
    assert fake.data["files/uid"] == record
    assert fake.data["search_index/a/a_good_film/uid"]["search_title"] == "a good film"
    assert fake.data["search_index/a/a_good_film/uid"]["movie_title"] == "A Good Film"
    assert fake.data["search_index/a/a_good_film/uid"]["file_size"] == 123456
    assert fake.data["search_index/a/a_good_film/uid"]["caption"] == "A description"
    assert fake.data["search_index/a/a_good_film/uid"]["source_channel_id"] == -100123
    assert fake.data["search_index/a/a_good_film/uid"]["source_message_id"] == 456
    assert fake.data["search_index/a/a_good_film/uid"]["file_id"] == "f"
    assert fake.data["search_tokens/a/a/uid"]["search_title"] == "a good film"
    assert fake.data["search_tokens/d/description/uid"]["file_id"] == "f"


def test_index_file_creates_tokens_from_filename_caption_and_uploader():
    entry = files.make_lookup_entry("uid", {
        "movie_title": "Ray Gunn", "original_filename": "@Uploader_Ray_gunn_1080p.mkv",
        "caption": "Sci-fi release", "sources": [{"uploader_username": "MovieHubOwner"}],
    })
    assert "ray" in entry[2]["search_text"].split()
    assert "moviehubowner" in entry[2]["search_text"].split()


def test_search_reads_bounded_prefix_index(monkeypatch):
    fake = FakeStore()
    fake.data["search_index/b"] = {
        "breaking_bad": {"uid1": {"file_unique_id": "uid1", "search_title": "breaking bad"}},
        "broadchurch": {"uid2": {"file_unique_id": "uid2", "search_title": "broadchurch"}},
    }
    monkeypatch.setattr(files, "store", fake)
    got = asyncio.run(search("breaking", candidate_limit=1))
    assert got and got[0]["id"] == "uid1"
    assert ("search_index/b", "breaking", 1) in fake.query_args
    assert any(path == "search_tokens/b" and start == "breaking" for path, start, _ in fake.query_args)


def test_search_finds_existing_gm_moviehub_prefixed_index_entry(monkeypatch):
    fake = FakeStore()
    fake.data["search_index/g"] = {
        "gm_moviehub_ray_gunn": {
            "uid-ray": {"file_unique_id": "uid-ray", "search_title": "gm moviehub ray gunn", "movie_title": "GM MOVIEHUB Ray gunn"}
        }
    }
    monkeypatch.setattr(files, "store", fake)
    got = asyncio.run(search("Ray gunn", candidate_limit=1))
    assert got and got[0]["id"] == "uid-ray"


def test_search_hydrates_legacy_index_entry_with_file_metadata(monkeypatch):
    class LegacyStore(FakeStore):
        async def get(self, path):
            if path == "files/uid1":
                return {"series_name": "Breaking Bad", "season": 1, "episode": 1, "quality": "1080p", "source_channel_id": -100123, "source_message_id": 456, "file_id": "cached-file"}
            return None

    fake = LegacyStore()
    fake.data["search_index/b"] = {
        "breaking_bad": {"uid1": {"file_unique_id": "uid1", "search_title": "breaking bad"}},
    }
    monkeypatch.setattr(files, "store", fake)
    got = asyncio.run(search("breaking", candidate_limit=1))
    assert got[0]["series_name"] == "Breaking Bad"
    assert got[0]["season"] == 1
    assert got[0]["episode"] == 1
    assert got[0]["source_channel_id"] == -100123
    assert got[0]["source_message_id"] == 456
    assert got[0]["file_id"] == "cached-file"


def test_search_does_not_download_entire_file_catalog_for_missing_index_entry(monkeypatch):
    """Normal search must stay bounded; historical unindexed rows should be
    re-indexed rather than forcing every user query to fetch the whole files
    branch (which gets slower as the database grows)."""
    class LegacyStore(FakeStore):
        def __init__(self):
            super().__init__()
            self.get_calls = []

        async def get(self, path):
            self.get_calls.append(path)
            if path == "files":
                return {"uid-tagged": {
                    "original_filename": "@OTHER_UPLOADER_Ray_gunn_1080p.mkv",
                    "movie_title": "Ray Gunn", "caption": "Uploaded by MovieHubOwner",
                    "sources": [{"uploader_username": "MovieHubOwner"}],
                    "file_id": "cached", "source_channel_id": -100123, "source_message_id": 88,
                }}
            return None

    fake = LegacyStore()
    monkeypatch.setattr(files, "store", fake)
    got = asyncio.run(search("Ray gunn", candidate_limit=5))
    assert got == []
    assert "files" not in fake.get_calls


def test_search_query_deadline_raises_instead_of_returning_empty_results(monkeypatch):
    class SlowRef(FakeRef):
        def get(self):
            time.sleep(0.55)
            return {}

    class SlowStore(FakeStore):
        def ref(self, path):
            return SlowRef(self, path)

    monkeypatch.setattr(files, "store", SlowStore())
    monkeypatch.setenv("SEARCH_DB_TIMEOUT_SECONDS", "0.5")
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(files.find_title_candidates("no such drama", limit=5))


def test_search_uses_default_mongodb_client_when_search_reader_initialization_fails(monkeypatch):
    class DefaultMongoStore(FakeStore):
        pass

    fake = DefaultMongoStore()
    fake.data["search_index/b"] = {
        "breaking_bad": {
            "uid1": {
                "file_unique_id": "uid1", "search_title": "breaking bad", "series_name": "Breaking Bad",
                "file_size": 1000, "caption": "", "source_channel_id": -100, "source_message_id": 123,
                "file_id": "cached",
            }
        }
    }
    monkeypatch.setattr(files, "MongoStore", DefaultMongoStore)
    monkeypatch.setattr(files, "store", fake)

    def broken_search_store(_timeout):
        raise RuntimeError("search reader unavailable")

    monkeypatch.setattr(files, "search_store", broken_search_store)
    result = asyncio.run(files.find_title_candidates("breaking bad", limit=5))
    assert result["uid1"]["series_name"] == "Breaking Bad"
    assert fake.query_args


def test_search_retries_reader_query_failure_on_default_mongodb_client(monkeypatch):
    class DefaultMongoStore(FakeStore):
        pass

    fake = DefaultMongoStore()
    fake.data["search_index/b"] = {
        "breaking_bad": {
            "uid1": {
                "file_unique_id": "uid1", "search_title": "breaking bad", "series_name": "Breaking Bad",
                "file_size": 1000, "caption": "", "source_channel_id": -100, "source_message_id": 123,
                "file_id": "cached",
            }
        }
    }

    class BrokenQuery:
        def order_by_key(self): return self
        def start_at(self, _value): return self
        def limit_to_first(self, _value): return self
        def get(self): raise ConnectionError("search client query failed")

    class BrokenReader:
        def ref(self, _path): return BrokenQuery()

    monkeypatch.setattr(files, "MongoStore", DefaultMongoStore)
    monkeypatch.setattr(files, "store", fake)
    monkeypatch.setattr(files, "search_store", lambda _timeout: BrokenReader())
    result = asyncio.run(files.find_title_candidates("breaking bad", limit=5))
    assert result["uid1"]["series_name"] == "Breaking Bad"
    assert len(fake.query_args) >= 2
