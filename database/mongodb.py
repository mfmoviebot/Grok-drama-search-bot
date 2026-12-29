"""Async-friendly MongoDB key/value document adapter.

Each logical path is stored as one document in the `kv` collection. This keeps
legacy bot data paths stable while moving persistence to MongoDB. Calls use
PyMongo in worker threads; transactions use optimistic compare-and-swap.
"""
from __future__ import annotations
import asyncio, os, random, time, logging
from typing import Any
from bson import ObjectId
from pymongo import MongoClient, ReturnDocument
from pymongo.errors import (DuplicateKeyError, AutoReconnect, NetworkTimeout, ServerSelectionTimeoutError, ConnectionFailure, WTimeoutError)

log = logging.getLogger(__name__)
_client = None
_database = None
_client_lock = __import__('threading').Lock()

def initialize_mongodb(uri: str | None = None, database_name: str | None = None):
    global _client, _database
    uri = (uri or os.getenv('MONGODB_URI') or os.getenv('MONGO_URI') or '').strip()
    if not uri:
        raise RuntimeError('Missing required environment variable: MONGODB_URI')
    name = (database_name or os.getenv('DATABASE_NAME') or 'mf_drama_bot').strip()
    if not name:
        raise RuntimeError('DATABASE_NAME cannot be empty')
    with _client_lock:
        if _client is None:
            _client = MongoClient(uri, serverSelectionTimeoutMS=int(os.getenv('MONGO_SERVER_SELECTION_TIMEOUT_MS','5000')), connectTimeoutMS=10000, socketTimeoutMS=15000, waitQueueTimeoutMS=5000, maxPoolSize=max(5, min(50, int(os.getenv('MONGO_MAX_POOL_SIZE', '10')))), minPoolSize=0, maxIdleTimeMS=30000, maxConnecting=2, retryWrites=True, appname='Grok-Drama-Search-Bot')
            _database = _client[name]
        elif _database.name != name:
            raise RuntimeError('MongoDB is already initialized with a different DATABASE_NAME')
    transient = (AutoReconnect, NetworkTimeout, ServerSelectionTimeoutError, ConnectionFailure, WTimeoutError)
    for attempt in range(3):
        try:
            _client.admin.command('ping')
            break
        except transient:
            if attempt == 2:
                raise
            time.sleep(0.5 * (2 ** attempt))
    # The unique path index also serves anchored path-prefix lookups; remove
    # the old duplicate non-unique index from earlier releases to save memory.
    try:
        if 'logical_path_lookup' in _database.kv.index_information():
            _database.kv.drop_index('logical_path_lookup')
    except Exception as exc:
        log.warning('Could not remove redundant MongoDB index (%s)', type(exc).__name__)
    _database.kv.create_index('path', unique=True, name='unique_logical_path')
    log.info('MongoDB connected; database=%s', name)
    return _database

def close_mongodb():
    global _client, _database
    with _client_lock:
        if _client is not None: _client.close()
        _client = _database = None

def _db():
    if _database is None: raise RuntimeError('MongoDB is not initialized; call initialize_mongodb() first')
    return _database

def _clean(path): return '/'.join(part for part in str(path or '').strip('/').split('/') if part)

class MongoQuery:
    def __init__(self, store, path): self.store=store; self.path=_clean(path); self.mode='key'; self.start=None; self.limit=None; self.child=None; self.equals=None; self.reverse=False
    def order_by_key(self): self.mode='key'; return self
    def order_by_child(self, field): self.mode='child'; self.child=field; return self
    def start_at(self, value): self.start=value; return self
    def limit_to_first(self, value): self.limit=max(1,int(value)); return self
    def limit_to_last(self, value): self.limit=max(1,int(value)); self.reverse=True; return self
    def equal_to(self, value): self.equals=value; return self
    def get(self):
        """Fetch only the requested child-key window using a MongoDB aggregation.

        Older versions loaded every document under a path prefix and applied
        start/limit in Python. A popular initial-letter bucket could therefore
        make a tiny search read thousands of unrelated title rows. This groups
        by the immediate child key in MongoDB, sorts and limits there, then
        rebuilds the small nested result expected by the legacy bot modules.
        """
        base = self.path
        prefix = base + '/' if base else ''
        depth = len(base.split('/')) if base else 0
        suffix = {"$substrCP": ["$path", len(prefix), {"$subtract": [{"$strLenCP": "$path"}, len(prefix)]}]}
        child_key = {"$arrayElemAt": [{"$split": [suffix, "/"]}, 0]}
        match = {"path": {"$regex": '^' + __import__('re').escape(prefix)}}
        pipeline = [
            {"$match": match},
            {"$project": {"path": 1, "value": 1, "child_key": child_key}},
        ]
        if self.mode == 'key' and self.start is not None:
            pipeline.append({"$match": {"child_key": {"$gte": str(self.start)}}})
        if self.mode == 'child' and self.equals is not None:
            pipeline.append({"$match": {f"value.{self.child}": self.equals}})
        direction = -1 if self.reverse else 1
        pipeline.extend([
            {"$sort": {"child_key": direction, "path": 1}},
            {"$group": {"_id": "$child_key", "rows": {"$push": {"path": "$path", "value": "$value"}}}},
            {"$sort": {"_id": direction}},
        ])
        if self.limit is not None:
            pipeline.append({"$limit": self.limit})
        groups = _db().kv.aggregate(pipeline, allowDiskUse=False)
        values = {}
        for group in groups:
            key = str(group.get('_id', ''))
            if not key:
                continue
            child_value = {}
            for row in group.get('rows', []):
                parts = str(row.get('path', '')).split('/')
                rest = parts[depth + 1:]
                if rest:
                    _put_nested(child_value, rest, row.get('value'))
                else:
                    child_value = row.get('value')
            values[key] = child_value
        return values



class MongoRef:
    def __init__(self, store, path): self.store=store; self.path=_clean(path)
    def get(self): return self.store._get_sync(self.path)
    def set(self, value): self.store._set_sync(self.path,value)
    def delete(self): self.store._delete_sync(self.path)
    def update(self, values): self.store._update_sync(self.path,values)
    def push(self):
        key=ObjectId().binary.hex()
        return MongoRef(self.store, f'{self.path}/{key}')
    def transaction(self, fn): return self.store._transaction_sync(self.path,fn)
    def order_by_key(self): return MongoQuery(self.store,self.path).order_by_key()
    def order_by_child(self, field): return MongoQuery(self.store,self.path).order_by_child(field)

class MongoStore:
    def __init__(self): pass
    def ref(self,path): return MongoRef(self,path)
    def _get_sync(self,path):
        path=_clean(path)
        if not path:
            rows=_db().kv.find({}, {'path':1,'value':1}); root={}
            for row in rows: _put_nested(root,row['path'].split('/'),row.get('value'))
            return root or None
        row=_db().kv.find_one({'path':path},{'value':1})
        if row: return row.get('value')
        prefix=path+'/'
        rows=list(_db().kv.find({'path':{'$regex':'^'+__import__('re').escape(prefix)}},{'path':1,'value':1}))
        if not rows: return None
        result={}
        for row in rows:
            rest=row['path'][len(prefix):].split('/')
            _put_nested(result,rest,row.get('value'))
        return result
    def _set_sync(self,path,value):
        path=_clean(path)
        if not path: raise ValueError('Replacing the database root is not supported')
        _db().kv.update_one({'path':path},{'$set':{'value':value},'$setOnInsert':{'revision':0}},upsert=True)
    def _delete_sync(self,path):
        path=_clean(path); prefix=path+'/' if path else ''
        if path: _db().kv.delete_many({'$or':[{'path':path},{'path':{'$regex':'^'+__import__('re').escape(prefix)}}]})
        else: _db().kv.delete_many({})
    def _update_sync(self,path,values):
        base=_clean(path)
        if not isinstance(values,dict): raise TypeError('update values must be a dictionary')
        if base:
            current=self._get_sync(base)
            merged=dict(current) if isinstance(current,dict) else {}
            for key,value in values.items():
                key=_clean(key)
                if not key or '/' in key: raise ValueError('Nested update keys must be simple field names')
                if value is None: merged.pop(key,None)
                else: merged[key]=value
            self._set_sync(base,merged)
            return
        for key,value in values.items():
            target=_clean(key)
            if not target: raise ValueError('Root update keys are required')
            if value is None: self._delete_sync(target)
            else: self._set_sync(target,value)
    def _transaction_sync(self,path,fn):
        path=_clean(path)
        for _ in range(30):
            row=_db().kv.find_one({'path':path})
            old=row.get('value') if row else None
            new=fn(old)
            if new==old: return old
            if row and new is None:
                deleted=_db().kv.delete_one({'_id':row['_id'],'revision':row.get('revision',0)})
                if deleted.deleted_count: return None
                continue
            if row:
                result=_db().kv.find_one_and_update({'_id':row['_id'],'revision':row.get('revision',0)}, {'$set':{'value':new},'$inc':{'revision':1}}, return_document=ReturnDocument.AFTER)
                if result: return result.get('value')
            else:
                try:
                    _db().kv.insert_one({'path':path,'value':new,'revision':0})
                    return new
                except DuplicateKeyError: pass
        raise RuntimeError('MongoDB transaction contention; retry the operation')
    async def _run_db(self, fn, *args):
        # Retry only transient network/selection failures. Validation and data
        # errors are surfaced immediately instead of being hidden by retries.
        transient = (AutoReconnect, NetworkTimeout, ServerSelectionTimeoutError, ConnectionFailure, WTimeoutError)
        for attempt in range(3):
            try:
                return await asyncio.to_thread(fn, *args)
            except transient:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.25 * (2 ** attempt) + random.random() * 0.1)

    async def get(self,path): return await self._run_db(self._get_sync,path)
    async def set(self,path,value): return await self._run_db(self._set_sync,path,value)
    async def update(self,path,values): return await self._run_db(self._update_sync,path,values)
    async def delete(self,path): return await self._run_db(self._delete_sync,path)
    async def push(self,path,value):
        key=ObjectId().binary.hex(); await self.set(f'{_clean(path)}/{key}',value); return key
    async def transaction(self,path,fn): return await self._run_db(self._transaction_sync,path,fn)
    async def retry(self,operation,attempts=4):
        for i in range(attempts):
            try: return await operation()
            except Exception:
                if i==attempts-1: raise
                await asyncio.sleep(min(8,.4*2**i)+random.random()*.2)

def _put_nested(target,parts,value):
    cur=target
    for part in parts[:-1]: cur=cur.setdefault(part,{})
    if parts: cur[parts[-1]]=value

def search_store(timeout_seconds=3.5): return MongoStore()
