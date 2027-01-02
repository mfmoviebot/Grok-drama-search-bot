"""Turso Cloud key/value adapter for the bot's existing hierarchical data API.

The bot keeps its logical paths (files/<uid>, users/<id>, settings/<key>, ...)
while storage moves to a single SQLite-compatible Turso table. Each public
operation opens a short-lived HTTP connection; synchronous driver calls run in
worker threads through the async facade.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
import uuid
from typing import Any

log = logging.getLogger(__name__)
_url: str | None = None
_token: str | None = None
_initialized = False


def initialize_turso(url: str | None = None, auth_token: str | None = None):
    """Validate credentials and create the key/value table and its index."""
    global _url, _token, _initialized
    _url = (url or os.getenv("TURSO_DATABASE_URL") or "").strip()
    _token = (auth_token or os.getenv("TURSO_AUTH_TOKEN") or "").strip()
    if not _url:
        raise RuntimeError("Missing required environment variable: TURSO_DATABASE_URL")
    if not _token:
        raise RuntimeError("Missing required environment variable: TURSO_AUTH_TOKEN")
    # Fail at startup if the remote database is unavailable or credentials are wrong.
    conn = _connect()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS bot_kv ("
            "path TEXT PRIMARY KEY, value TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0)"
        )
        conn.commit()
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    _initialized = True
    log.info("Turso database connected and schema is ready")
    return True


def close_turso():
    """No persistent socket is held; reset credentials during shutdown."""
    global _url, _token, _initialized
    _url = _token = None
    _initialized = False


def _connect():
    if not _url or not _token:
        raise RuntimeError("Turso is not initialized; set TURSO_DATABASE_URL and TURSO_AUTH_TOKEN")
    try:
        import turso_serverless
    except ImportError as exc:
        raise RuntimeError("Missing dependency turso_serverless; install requirements.txt") from exc
    return turso_serverless.connect(_url, auth_token=_token)


def _clean(path: Any) -> str:
    return "/".join(part for part in str(path or "").strip("/").split("/") if part)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _load(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _put_nested(target: dict, parts: list[str], value: Any):
    cur = target
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    if parts:
        cur[parts[-1]] = value


class TursoQuery:
    def __init__(self, store: "TursoStore", path: str):
        self.store = store
        self.path = _clean(path)
        self.mode = "key"
        self.start = None
        self.limit = None
        self.child = None
        self.equals = None
        self.reverse = False

    def order_by_key(self):
        self.mode = "key"
        return self

    def order_by_child(self, field):
        self.mode = "child"
        self.child = str(field)
        return self

    def start_at(self, value):
        self.start = value
        return self

    def limit_to_first(self, value):
        self.limit = max(1, int(value))
        self.reverse = False
        return self

    def limit_to_last(self, value):
        self.limit = max(1, int(value))
        self.reverse = True
        return self

    def equal_to(self, value):
        self.equals = value
        return self

    def get(self):
        """Return immediate child nodes; key queries are limited in SQL."""
        conn = _connect()
        try:
            base = self.path
            prefix = base + "/" if base else ""
            if self.mode == "key" and prefix:
                offset = len(prefix) + 1  # SQLite substr() is one-based.
                rest = f"substr(path,{offset})"
                child_expr = (
                    f"CASE WHEN instr({rest},'/')=0 THEN {rest} "
                    f"ELSE substr({rest},1,instr({rest},'/')-1) END"
                )
                where = "path>=? AND path<?"
                params: list[Any] = [prefix, prefix + "\uffff"]
                if self.start is not None:
                    where += f" AND ({child_expr})>=?"
                    params.append(str(self.start))
                sql = f"WITH keyed AS (SELECT path,value,{child_expr} AS child_key FROM bot_kv WHERE {where}), "
                sql += "selected AS (SELECT DISTINCT child_key FROM keyed ORDER BY child_key "
                sql += "DESC" if self.reverse else "ASC"
                if self.limit is not None:
                    sql += " LIMIT ?"
                    params.append(self.limit)
                sql += ") SELECT keyed.path,keyed.value,keyed.child_key FROM keyed "
                sql += "JOIN selected ON selected.child_key=keyed.child_key ORDER BY keyed.child_key "
                sql += "DESC" if self.reverse else "ASC"
                sql += ", keyed.path"
                rows = conn.execute(sql, tuple(params)).fetchall()
                grouped: dict[str, dict] = {}
                for row_path, raw_value, key in rows:
                    rest_path = str(row_path)[len(prefix):].split("/")
                    if len(rest_path) == 1:
                        grouped[str(key)] = _load(raw_value)
                    else:
                        node = grouped.setdefault(str(key), {})
                        if not isinstance(node, dict):
                            node = grouped[str(key)] = {}
                        _put_nested(node, rest_path[1:], _load(raw_value))
                return grouped

            if prefix:
                rows = conn.execute(
                    "SELECT path,value FROM bot_kv WHERE path>=? AND path<? ORDER BY path",
                    (prefix, prefix + "\uffff"),
                ).fetchall()
            else:
                rows = conn.execute("SELECT path,value FROM bot_kv ORDER BY path").fetchall()
        finally:
            conn.close()

        grouped: dict[str, dict] = {}
        for path, raw_value in rows:
            rest = str(path)[len(prefix):] if prefix else str(path)
            if not rest:
                continue
            parts = rest.split("/")
            key = parts[0]
            if len(parts) == 1:
                grouped[key] = _load(raw_value)
            else:
                node = grouped.setdefault(key, {})
                if not isinstance(node, dict):
                    node = grouped[key] = {}
                _put_nested(node, parts[1:], _load(raw_value))

        items = list(grouped.items())
        if self.mode == "child":
            items = [(key, value) for key, value in items
                     if isinstance(value, dict) and (self.equals is None or value.get(self.child) == self.equals)]
            items.sort(key=lambda pair: str((pair[1] or {}).get(self.child, "")), reverse=self.reverse)
        else:
            items.sort(key=lambda pair: str(pair[0]), reverse=self.reverse)
            if self.start is not None:
                items = [(key, value) for key, value in items if str(key) >= str(self.start)]
        if self.limit is not None:
            items = items[:self.limit]
        return dict(items)



class TursoRef:
    def __init__(self, store: "TursoStore", path: str):
        self.store = store
        self.path = _clean(path)

    def get(self):
        return self.store._get_sync(self.path)

    def set(self, value):
        return self.store._set_sync(self.path, value)

    def delete(self):
        return self.store._delete_sync(self.path)

    def update(self, values):
        return self.store._update_sync(self.path, values)

    def push(self):
        key = uuid.uuid4().hex
        return TursoRef(self.store, f"{self.path}/{key}")

    def transaction(self, fn):
        return self.store._transaction_sync(self.path, fn)

    def order_by_key(self):
        return TursoQuery(self.store, self.path).order_by_key()

    def order_by_child(self, field):
        return TursoQuery(self.store, self.path).order_by_child(field)


class TursoStore:
    """Async facade preserving the project's former MongoStore key/value API."""
    def ref(self, path):
        return TursoRef(self, path)

    def _get_sync(self, path):
        path = _clean(path)
        conn = _connect()
        try:
            if not path:
                rows = conn.execute("SELECT path,value FROM bot_kv ORDER BY path").fetchall()
                result = {}
                for row_path, raw in rows:
                    _put_nested(result, str(row_path).split("/"), _load(raw))
                return result or None
            row = conn.execute("SELECT value FROM bot_kv WHERE path=?", (path,)).fetchone()
            if row:
                return _load(row[0])
            prefix = path + "/"
            rows = conn.execute(
                "SELECT path,value FROM bot_kv WHERE path>=? AND path<? ORDER BY path",
                (prefix, prefix + "\uffff"),
            ).fetchall()
            if not rows:
                return None
            result = {}
            for row_path, raw in rows:
                _put_nested(result, str(row_path)[len(prefix):].split("/"), _load(raw))
            return result
        finally:
            conn.close()

    def _set_sync(self, path, value):
        path = _clean(path)
        if not path:
            raise ValueError("Replacing the database root is not supported")
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO bot_kv(path,value,revision) VALUES(?,?,0) "
                "ON CONFLICT(path) DO UPDATE SET value=excluded.value, revision=bot_kv.revision+1",
                (path, _dump(value)),
            )
            conn.commit()
        finally:
            conn.close()

    def _delete_sync(self, path):
        path = _clean(path)
        conn = _connect()
        try:
            if path:
                prefix = path + "/"
                conn.execute("DELETE FROM bot_kv WHERE path=? OR (path>=? AND path<?)", (path, prefix, prefix + "\uffff"))
            else:
                conn.execute("DELETE FROM bot_kv")
            conn.commit()
        finally:
            conn.close()

    def _update_sync(self, path, values):
        base = _clean(path)
        if not isinstance(values, dict):
            raise TypeError("update values must be a dictionary")
        if base:
            current = self._get_sync(base)
            merged = dict(current) if isinstance(current, dict) else {}
            for key, value in values.items():
                key = _clean(key)
                if not key or "/" in key:
                    raise ValueError("Nested update keys must be simple field names")
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value
            self._set_sync(base, merged)
            return
        conn = _connect()
        try:
            # One transaction for one file's record + searchable projections.
            conn.execute("BEGIN")
            for key, value in values.items():
                target = _clean(key)
                if not target:
                    raise ValueError("Root update keys are required")
                if value is None:
                    prefix = target + "/"
                    conn.execute("DELETE FROM bot_kv WHERE path=? OR (path>=? AND path<?)", (target, prefix, prefix + "\uffff"))
                else:
                    conn.execute(
                        "INSERT INTO bot_kv(path,value,revision) VALUES(?,?,0) "
                        "ON CONFLICT(path) DO UPDATE SET value=excluded.value, revision=bot_kv.revision+1",
                        (target, _dump(value)),
                    )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def _transaction_sync(self, path, fn):
        path = _clean(path)
        for _ in range(30):
            conn = _connect()
            try:
                row = conn.execute("SELECT value,revision FROM bot_kv WHERE path=?", (path,)).fetchone()
                old = _load(row[0]) if row else None
                revision = int(row[1]) if row else None
                new = fn(old)
                if new == old:
                    return old
                if row and new is None:
                    result = conn.execute("DELETE FROM bot_kv WHERE path=? AND revision=?", (path, revision))
                    conn.commit()
                    if getattr(result, "rowcount", 0):
                        return None
                    continue
                if row:
                    result = conn.execute(
                        "UPDATE bot_kv SET value=?,revision=revision+1 WHERE path=? AND revision=?",
                        (_dump(new), path, revision),
                    )
                    conn.commit()
                    if getattr(result, "rowcount", 0):
                        return new
                else:
                    result = conn.execute(
                        "INSERT OR IGNORE INTO bot_kv(path,value,revision) VALUES(?,?,0)",
                        (path, _dump(new)),
                    )
                    conn.commit()
                    if getattr(result, "rowcount", 0):
                        return new
            finally:
                conn.close()
            time.sleep(0.01 + random.random() * 0.02)
        raise RuntimeError("Turso transaction contention; retry the operation")

    async def _run_db(self, fn, *args):
        for attempt in range(3):
            try:
                return await asyncio.to_thread(fn, *args)
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.25 * (2 ** attempt) + random.random() * 0.1)

    async def get(self, path):
        return await self._run_db(self._get_sync, path)

    async def set(self, path, value):
        return await self._run_db(self._set_sync, path, value)

    async def update(self, path, values):
        return await self._run_db(self._update_sync, path, values)

    async def delete(self, path):
        return await self._run_db(self._delete_sync, path)

    async def push(self, path, value):
        key = uuid.uuid4().hex
        await self.set(f"{_clean(path)}/{key}", value)
        return key

    async def transaction(self, path, fn):
        return await self._run_db(self._transaction_sync, path, fn)

    async def retry(self, operation, attempts=4):
        attempts = max(1, int(attempts))
        for index in range(attempts):
            try:
                return await operation()
            except Exception:
                if index + 1 >= attempts:
                    raise
                await asyncio.sleep(min(8, 0.4 * (2 ** index)) + random.random() * 0.2)

    async def ping(self):
        return await self._run_db(_ping_sync)

    async def stats(self):
        return await self._run_db(_stats_sync)


def _ping_sync():
    conn = _connect()
    try:
        row = conn.execute("SELECT 1").fetchone()
        return bool(row and row[0] == 1)
    finally:
        conn.close()


def _stats_sync():
    conn = _connect()
    try:
        row_count = conn.execute("SELECT COUNT(*) FROM bot_kv").fetchone()[0]
        size = conn.execute("SELECT COALESCE(SUM(length(path)+length(value)),0) FROM bot_kv").fetchone()[0]
        return {"rows": int(row_count or 0), "dataSize": int(size or 0), "storageSize": int(size or 0)}
    finally:
        conn.close()


def search_store(timeout_seconds=3.5):
    # Turso's HTTP driver uses the same managed connection settings for searches.
    return TursoStore()
