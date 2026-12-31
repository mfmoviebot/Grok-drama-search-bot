"""MongoDB persistence for indexed media and bounded title lookup."""
import asyncio
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from database.mongodb import MongoStore, search_store
from pymongo import UpdateOne
from pymongo.errors import BulkWriteError

store = MongoStore()
log = logging.getLogger(__name__)
_FILE_CATALOG_CACHE = None
_FILE_CATALOG_STORE_ID = None
_FILE_CATALOG_LOADED_AT = 0.0


def invalidate_file_catalog():
    global _FILE_CATALOG_CACHE, _FILE_CATALOG_STORE_ID, _FILE_CATALOG_LOADED_AT
    from helpers.cache import search_cache
    search_cache.invalidate()
    _FILE_CATALOG_CACHE = None
    _FILE_CATALOG_STORE_ID = None
    _FILE_CATALOG_LOADED_AT = 0.0


async def _get_file_catalog():
    global _FILE_CATALOG_CACHE, _FILE_CATALOG_STORE_ID, _FILE_CATALOG_LOADED_AT
    now = datetime.now(timezone.utc).timestamp()
    store_id = id(store)
    if _FILE_CATALOG_STORE_ID == store_id and isinstance(_FILE_CATALOG_CACHE, dict) and now - _FILE_CATALOG_LOADED_AT < 120:
        return _FILE_CATALOG_CACHE
    data = await store.get("files") or {}
    _FILE_CATALOG_CACHE = data if isinstance(data, dict) else {}
    _FILE_CATALOG_STORE_ID = store_id
    _FILE_CATALOG_LOADED_AT = now
    return _FILE_CATALOG_CACHE


def normalize_title(value):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def lookup_key(value):
    return normalize_title(value).replace(" ", "_")


def _search_ref(path, timeout_seconds):
    if isinstance(store, MongoStore):
        try:
            return search_store(timeout_seconds).ref(path)
        except Exception as exc:
            # Search must remain available through the already initialized
            # default app if the optional timeout-specific app cannot start.
            log.warning("Search reader initialization failed; using default MongoDB client (%s)", type(exc).__name__)
            return store.ref(path)
    return store.ref(path)


def make_lookup_entry(uid, record):
    title = record.get("movie_title") or record.get("series_name") or record.get("original_filename") or ""
    normalized = normalize_title(title)
    text_parts = []
    for field in ("movie_title", "series_name", "original_filename", "caption", "quality", "language", "format"):
        value = record.get(field)
        if value:
            text_parts.append(str(value))
    sources = record.get("sources") or []
    if isinstance(sources, dict):
        sources = list(sources.values())
    for source in sources:
        if isinstance(source, dict):
            for field in ("username", "uploader_username", "uploaded_by", "channel_title", "channel_username", "caption"):
                if source.get(field):
                    text_parts.append(str(source[field]))
    if record.get("source_channel_title"):
        text_parts.append(str(record["source_channel_title"]))
    search_text = normalize_title(" ".join(text_parts))
    if not normalized and not search_text:
        return None
    entry = {"file_unique_id": uid, "search_title": normalized or search_text, "search_text": search_text}
    if record.get("original_filename"):
        entry["normalized_filename"] = normalize_title(str(record["original_filename"]))
    for field in ("movie_title", "series_name", "original_filename", "classification", "season", "episode", "episode_end", "quality", "language", "format", "file_size", "caption", "file_id"):
        if record.get(field) is not None:
            entry[field] = record[field]
    for field in ("source_channel_id", "source_message_id", "sources"):
        if record.get(field) is not None:
            entry[field] = record[field]
    return (normalized or search_text)[0], lookup_key(normalized or search_text), entry


async def index_file(uid, record, persistence=None):
    """Claim UID transactionally, then publish file and searchable lookup atomically."""
    global _FILE_CATALOG_LOADED_AT
    dbstore = persistence or store
    claim_path = "file_unique_ids/" + str(uid)
    reservation = {"state": "indexing", "token": uuid.uuid4().hex, "reserved_at": datetime.now(timezone.utc).isoformat()}
    def reserve(current):
        if current is None:
            return reservation
        if isinstance(current, dict) and current.get("state") == "indexing":
            try:
                age = datetime.now(timezone.utc) - datetime.fromisoformat(current["reserved_at"].replace("Z", "+00:00"))
                if age > timedelta(minutes=10):
                    return reservation
            except (KeyError, TypeError, ValueError):
                return reservation
        return current
    claimed = await dbstore.transaction(claim_path, reserve)
    # MongoDB transaction can return the existing value when another indexer
    # won or when this file was already indexed. The winning indexer publishes
    # the record and search projections, so a duplicate claim is a safe skip
    # (history scans rely on this to skip already-indexed media). A stuck
    # reservation older than ten minutes is taken over by reserve() above.
    if claimed != reservation:
        return False

    file_key = str(uid)
    lookup = make_lookup_entry(file_key, record)
    updates = {"files/" + file_key: record, claim_path: {"state": "indexed", "file_id": file_key}}
    if lookup:
        initial, title_key, entry = lookup
        updates[f"search_index/{initial}/{title_key}/{file_key}"] = entry
        # Index every searchable word so terms can match regardless of uploader
        # prefixes or where they occur (filename, caption, title, or source).
        search_text = entry.get("search_text", "")
        for token in set(search_text.split()):
            if token:
                updates[f"search_tokens/{token[0]}/{token}/{file_key}"] = entry
    try:
        await dbstore.update("", updates)
    except Exception:
        # Release only our reservation so a later delivery can retry indexing.
        await dbstore.transaction(claim_path, lambda current: None if current == reservation else current)
        raise
    if dbstore is store and _FILE_CATALOG_STORE_ID == id(store) and isinstance(_FILE_CATALOG_CACHE, dict):
        _FILE_CATALOG_CACHE[file_key] = record
        _FILE_CATALOG_LOADED_AT = datetime.now(timezone.utc).timestamp()
    if dbstore is store:
        # Runtime import avoids a module cycle while keeping search results fresh
        # immediately after an admin or channel-index operation publishes a file.
        try:
            from helpers.cache import search_cache
            search_cache.invalidate()
        except Exception:
            pass
    return True


async def index_files_batch(records, persistence=None):
    """Index a bounded batch using MongoDB bulk writes. Returns newly indexed UIDs.

    The history importer uses this to avoid one round-trip per file. For non-Mongo
    test/custom stores, it safely falls back to the existing transactional path.
    """
    dbstore = persistence or store
    unique = {}
    for record in records or []:
        uid = str(record.get("file_unique_id") or "")
        if uid and uid not in unique:
            unique[uid] = record
    if not unique:
        return []
    if not isinstance(dbstore, MongoStore):
        inserted = []
        for uid, record in unique.items():
            if await index_file(uid, record, persistence=dbstore):
                inserted.append(uid)
        return inserted

    def write_batch():
        from database.mongodb import _db
        collection = _db().kv
        items = list(unique.items())
        claims = [
            UpdateOne(
                {"path": "file_unique_ids/" + uid},
                {"$setOnInsert": {"value": {"state": "indexed", "file_id": uid}, "revision": 0}},
                upsert=True,
            )
            for uid, _ in items
        ]
        try:
            claim_result = collection.bulk_write(claims, ordered=False)
            inserted_indexes = set((claim_result.upserted_ids or {}).keys())
        except BulkWriteError as exc:
            details = exc.details or {}
            inserted_indexes = {int(row["index"]) for row in details.get("upserted", []) if "index" in row}
            # Duplicate-key races mean another indexer won the UID claim; those
            # rows are intentionally skipped, while successful claims continue.
            non_duplicate = [e for e in details.get("writeErrors", []) if e.get("code") != 11000]
            if non_duplicate:
                raise
        new_items = [(uid, record) for index, (uid, record) in enumerate(items) if index in inserted_indexes]
        if not new_items:
            return []

        writes = []
        for uid, record in new_items:
            writes.append(UpdateOne({"path": "files/" + uid}, {"$set": {"value": record}, "$setOnInsert": {"revision": 0}}, upsert=True))
            lookup = make_lookup_entry(uid, record)
            if not lookup:
                continue
            initial, title_key, entry = lookup
            writes.append(UpdateOne({"path": f"search_index/{initial}/{title_key}/{uid}"}, {"$set": {"value": entry}, "$setOnInsert": {"revision": 0}}, upsert=True))
            for token in set(entry.get("search_text", "").split()):
                if token:
                    writes.append(UpdateOne({"path": f"search_tokens/{token[0]}/{token}/{uid}"}, {"$set": {"value": entry}, "$setOnInsert": {"revision": 0}}, upsert=True))
        if writes:
            collection.bulk_write(writes, ordered=False)
        return [uid for uid, _ in new_items]

    inserted = await asyncio.to_thread(write_batch)
    if inserted and dbstore is store:
        invalidate_file_catalog()
    return inserted


async def find_title_candidates(query, limit=50):
    """Fetch a bounded set of title/token candidates without scanning files.

    Title-prefix and token projections are queried concurrently. Older code
    fetched the entire ``files`` branch whenever fewer than ``limit`` results
    were found; because most searches return far fewer than 100 matches, that
    made normal searches download and scan the whole catalog. The indexed
    projections cover current records; legacy indexed rows are hydrated below
    with bounded parallel point reads.
    """
    normalized = normalize_title(query)
    if not normalized:
        return {}
    limit = max(1, min(int(limit), 100))
    initial = normalized[0]
    timeout_seconds = max(0.5, min(float(os.getenv("SEARCH_DB_TIMEOUT_SECONDS", "3.5")), 10.0))

    async def read_query(query, fallback_query=None):
        # PyMongo query calls are synchronous, so run them in a worker thread.
        # Bound the coroutine so Telegram can return a temporary error promptly;
        # the SDK's worker thread may finish its HTTP request afterward.
        try:
            return await asyncio.wait_for(asyncio.to_thread(query.get), timeout=timeout_seconds)
        except Exception as exc:
            if fallback_query is None:
                raise
            log.warning("Search-reader query failed; retrying default MongoDB client (%s)", type(exc).__name__)
            # This is a single bounded retry, only for MongoDB-backed stores;
            # do not let fallback extend the initial-result deadline indefinitely.
            return await asyncio.wait_for(
                asyncio.to_thread(fallback_query.get), timeout=min(timeout_seconds, 1.5)
            )

    def key_queries(path, start, count):
        reader_ref = _search_ref(path, timeout_seconds)
        reader_query = reader_ref.order_by_key().start_at(start).limit_to_first(count)
        if isinstance(store, MongoStore):
            default_query = store.ref(path).order_by_key().start_at(start).limit_to_first(count)
        else:
            default_query = None
        return reader_query, default_query

    async def fetch(branch_initial, start, count, required_prefix):
        path = "search_index/" + branch_initial
        query, fallback = key_queries(path, start, count)
        result = await read_query(query, fallback)
        records = {}
        for title_key, entries in (result or {}).items():
            if not title_key.startswith(required_prefix):
                continue
            for uid, entry in (entries or {}).items():
                if len(records) >= limit:
                    return records
                records[uid] = {**entry, "search_title": entry.get("search_title") or title_key.replace("_", " ")}
        return records

    async def fetch_tokens():
        tokens = list(dict.fromkeys(normalized.split()))
        # Keep the RTDB fan-out bounded for long free-text input while selecting
        # informative terms first. Candidate ranking still uses the full query.
        tokens = sorted(tokens, key=lambda token: (-len(token), token))[:3]
        async def fetch_token(token):
            if not token:
                return {}
            path = "search_tokens/" + token[0]
            query, fallback = key_queries(path, token, limit)
            result = await read_query(query, fallback)
            found = {}
            for indexed_token, entries in (result or {}).items():
                if not indexed_token.startswith(token):
                    continue
                for uid, entry in (entries or {}).items():
                    found[uid] = {**entry, "search_title": entry.get("search_title") or indexed_token}
            return found
        token_tasks = [asyncio.create_task(fetch_token(token)) for token in tokens]
        try:
            return await asyncio.gather(*token_tasks)
        except BaseException:
            for task in token_tasks:
                task.cancel()
            await asyncio.gather(*token_tasks, return_exceptions=True)
            raise

    # Prefix and token indexes run concurrently instead of serially. Token
    # matches include words in captions/uploader tags as well as titles.
    prefix_task = asyncio.create_task(
        fetch(initial, lookup_key(normalized), limit, lookup_key(normalized))
    )
    token_task = asyncio.create_task(fetch_tokens())
    try:
        prefix_records, token_sets = await asyncio.gather(prefix_task, token_task)
    except BaseException:
        prefix_task.cancel()
        token_task.cancel()
        await asyncio.gather(prefix_task, token_task, return_exceptions=True)
        raise
    records = dict(prefix_records)
    for token_records in token_sets:
        for uid, entry in token_records.items():
            records.setdefault(uid, entry)
            if len(records) >= limit:
                break

    # Fuzzy typo and old uploader-prefix compatibility are bounded fallbacks;
    # only run when the modern indexes yielded no candidate at all.
    if not records:
        records = await fetch(initial, initial, min(limit * 3, 100), initial)
    if not records:
        legacy_prefix = lookup_key("gm moviehub " + normalized)
        records = await fetch(legacy_prefix[0], legacy_prefix, limit, legacy_prefix)

    # Older versions wrote only the normalized title into search_index. Hydrate
    # bounded candidates so legacy selection and delivery still get source IDs.
    legacy = [(uid, row) for uid, row in records.items()
              if not (row.get("series_name") or row.get("movie_title"))
              or row.get("file_size") is None or row.get("caption") is None
              or row.get("source_channel_id") is None or row.get("source_message_id") is None
              or row.get("file_id") is None]
    if legacy and hasattr(store, "get"):
        async def hydrate(uid, row):
            if isinstance(store, MongoStore):
                path = "files/" + str(uid)
                try:
                    full = await asyncio.wait_for(
                        asyncio.to_thread(_search_ref(path, timeout_seconds).get),
                        timeout=timeout_seconds,
                    )
                except Exception as exc:
                    log.warning("Search-reader file hydration failed; retrying default MongoDB client (%s)", type(exc).__name__)
                    full = await asyncio.wait_for(
                        asyncio.to_thread(store.ref(path).get), timeout=min(timeout_seconds, 1.5)
                    )
            else:
                full = await asyncio.wait_for(
                    store.get("files/" + str(uid)), timeout=timeout_seconds
                )
            if not isinstance(full, dict):
                return uid, row
            merged = dict(row)
            for field in ("movie_title", "series_name", "original_filename", "classification", "season", "episode", "episode_end", "quality", "language", "format", "file_size", "caption", "file_id", "source_channel_id", "source_message_id", "sources"):
                if full.get(field) is not None:
                    merged[field] = full[field]
            if merged.get("caption") is None:
                sources = full.get("sources") or []
                merged["caption"] = sources[0].get("caption", "") if sources and isinstance(sources[0], dict) else ""
            return uid, merged
        enriched = await asyncio.gather(*(hydrate(uid, row) for uid, row in legacy))
        records.update(enriched)
    return records
