"""Backward-compatible import shim; persistence is now handled by Turso."""
from database.turso import TursoStore, initialize_turso, close_turso, search_store

MongoStore = TursoStore  # legacy alias; no MongoDB driver or connection is used
initialize_mongodb = initialize_turso
close_mongodb = close_turso


def _db():
    """Legacy compatibility: return a small status facade, not a Mongo client."""
    class _Status:
        def command(self, name):
            if name in {"ping", "dbStats"}:
                return {"ok": 1}
            raise ValueError(f"Unsupported legacy database command: {name}")
    return _Status()
