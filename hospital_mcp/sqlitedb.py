"""Offline storage: a single SQLite file that behaves like the MongoDB collections this project uses.

    MONGO_URI=sqlite://data/hospital.db        (relative to the project folder, or an absolute path)

* No server to install: SQLite ships with Python. Works with no internet.
* Several processes (web portal + MCP server) can use the same file at the same time. Every write runs in
  an IMMEDIATE transaction, so unique-index checks (double-booking guards) hold across processes.
* Documents are stored as JSON, one table per collection. Query and update logic is shared with the
  in-memory store (memdb), so both behave identically and the same tests cover them.
Designed for one hospital laptop or a small intranet, not for thousands of concurrent users.
"""
import json
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, List, Optional

from .memdb import Collection as MemCollection, Cursor, DuplicateKeyError


def _default(o: Any) -> Any:
    if isinstance(o, datetime):
        return {"$dt": o.isoformat()}
    if isinstance(o, date):
        return {"$date": o.isoformat()}
    raise TypeError(f"Cannot store {type(o).__name__}")


def _hook(d: dict) -> Any:
    if len(d) == 1:
        if "$dt" in d:
            return datetime.fromisoformat(d["$dt"])
        if "$date" in d:
            return date.fromisoformat(d["$date"])
    return d


def encode(doc: dict) -> str:
    return json.dumps(doc, default=_default, sort_keys=True, separators=(",", ":"))


def decode(text: str) -> dict:
    return json.loads(text, object_hook=_hook)


class SqliteCollection:
    def __init__(self, db: "SqliteDatabase", name: str):
        if not name.replace("_", "").isalnum():
            raise ValueError(f"bad collection name {name!r}")
        self.db, self.name, self.table = db, name, f"c_{name}"
        db._ensure_table(self.table)

    @property
    def _indexes(self) -> list:
        return self.db._indexes.setdefault(self.name, [])

    def _tx(self, write: bool, fn: Callable[[MemCollection], Any]) -> Any:
        conn = self.db._conn()
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            rows = conn.execute(f"SELECT id, doc FROM {self.table}").fetchall()
            mem = MemCollection(self.name, threading.RLock())
            mem._docs = [decode(d) for _, d in rows]
            mem._indexes = self._indexes
            result = fn(mem)
            if write:
                before = dict(rows)
                after = {str(d["_id"]): encode(d) for d in mem._docs}
                gone = [(i,) for i in before if i not in after]
                changed = [(i, d) for i, d in after.items() if before.get(i) != d]
                if gone:
                    conn.executemany(f"DELETE FROM {self.table} WHERE id = ?", gone)
                if changed:
                    conn.executemany(f"INSERT OR REPLACE INTO {self.table} (id, doc) VALUES (?, ?)", changed)
            conn.execute("COMMIT")
            return result
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    # ---- indexes ----------------------------------------------------------
    def create_index(self, keys, unique: bool = False, partialFilterExpression: Optional[dict] = None, **kw):
        probe = MemCollection(self.name, threading.RLock())
        probe._indexes = self._indexes
        return probe.create_index(keys, unique=unique, partialFilterExpression=partialFilterExpression, **kw)

    # ---- writes -----------------------------------------------------------
    def insert_one(self, doc: dict):
        if not self._indexes:   # fast path (audit log, locks): only the primary key can clash
            import uuid
            doc.setdefault("_id", uuid.uuid4().hex)
            conn = self.db._conn()
            try:
                with conn:
                    conn.execute(f"INSERT INTO {self.table} (id, doc) VALUES (?, ?)", (str(doc["_id"]), encode(doc)))
            except sqlite3.IntegrityError:
                raise DuplicateKeyError(f"{self.name}: duplicate _id {doc['_id']!r}")
            from .memdb import _Result
            return _Result(inserted_id=doc["_id"])
        return self._tx(True, lambda m: m.insert_one(doc))

    def insert_many(self, docs):
        return self._tx(True, lambda m: m.insert_many(docs))

    def update_one(self, query: dict, update: dict, upsert: bool = False):
        return self._tx(True, lambda m: m.update_one(query, update, upsert=upsert))

    def update_many(self, query: dict, update: dict, upsert: bool = False):
        return self._tx(True, lambda m: m.update_many(query, update, upsert=upsert))

    def find_one_and_update(self, query: dict, update: dict, **kw):
        return self._tx(True, lambda m: m.find_one_and_update(query, update, **kw))

    def delete_one(self, query: dict):
        return self._tx(True, lambda m: m.delete_one(query))

    def delete_many(self, query: dict):
        return self._tx(True, lambda m: m.delete_many(query))

    def find_one_and_delete(self, query: dict, **kw):
        return self._tx(True, lambda m: m.find_one_and_delete(query, **kw))

    def drop(self) -> None:
        conn = self.db._conn()
        with conn:
            conn.execute(f"DELETE FROM {self.table}")

    # ---- reads ------------------------------------------------------------
    def find(self, query: Optional[dict] = None, *a, **k) -> Cursor:
        return self._tx(False, lambda m: Cursor([d for d in m._docs if _match(d, query)]))

    def find_one(self, query: Optional[dict] = None, *a, sort=None, **k):
        return self._tx(False, lambda m: m.find_one(query, sort=sort))

    def count_documents(self, query: Optional[dict] = None, **k) -> int:
        return self._tx(False, lambda m: m.count_documents(query))

    def distinct(self, key: str, query: Optional[dict] = None) -> list:
        return self._tx(False, lambda m: m.distinct(key, query))


def _match(doc, query):
    from .memdb import match
    return match(doc, query)


class SqliteDatabase:
    def __init__(self, path: str, name: str = "hospital_mcp"):
        self.path, self.name = str(path), name
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._indexes: dict = {}
        self._tables: set = set()
        self._lock = threading.Lock()
        conn = self._conn()
        conn.execute("PRAGMA journal_mode=WAL")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def _ensure_table(self, table: str) -> None:
        if table in self._tables:
            return
        with self._lock:
            self._conn().execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, doc TEXT NOT NULL)")
            self._tables.add(table)

    def __getitem__(self, name: str) -> SqliteCollection:
        return SqliteCollection(self, name)

    def __getattr__(self, name: str) -> SqliteCollection:
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]

    def list_collection_names(self) -> List[str]:
        rows = self._conn().execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'c\\_%' ESCAPE '\\'")
        return [r[0][2:] for r in rows]
