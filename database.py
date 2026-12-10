"""Async MongoDB client, lifespan management, and index initialization."""

import os
from typing import Optional

from pymongo import ASCENDING, DESCENDING, AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

_client: Optional[AsyncMongoClient] = None
_db: Optional[AsyncDatabase] = None


def get_mongo_uri() -> str:
    return os.getenv("MONGO_URI", "mongodb://localhost:27017")


def get_mongo_db_name() -> str:
    return os.getenv("MONGO_DB", "hospital")


async def connect_db() -> AsyncDatabase:
    """Create one AsyncMongoClient per process and ensure indexes."""
    global _client, _db
    if _client is None:
        _client = AsyncMongoClient(get_mongo_uri())
        _db = _client[get_mongo_db_name()]
        await ensure_indexes(_db)
    return _db


async def close_db() -> None:
    """Close the AsyncMongoClient on application shutdown."""
    global _client, _db
    if _client is not None:
        await _client.close()
        _client = None
        _db = None


def get_db() -> AsyncDatabase:
    """Return the active AsyncDatabase instance."""
    if _db is None:
        raise RuntimeError("Database is not initialized. Call connect_db() first.")
    return _db


def get_client() -> AsyncMongoClient:
    """Return the active AsyncMongoClient instance (needed for transactions)."""
    if _client is None:
        raise RuntimeError("Database client is not initialized. Call connect_db() first.")
    return _client


async def ensure_indexes(db: AsyncDatabase) -> None:
    """Create required unique and query indexes for auth, keys, usage, and billing."""
    await db.users.create_index("email", unique=True)

    await db.api_keys.create_index("key_hash", unique=True)
    await db.api_keys.create_index("user_id")

    await db.usage_logs.create_index([("user_id", ASCENDING), ("timestamp", DESCENDING)])

    await db.billing_orders.create_index("order_ref", unique=True)
    await db.billing_orders.create_index(
        "payment_id",
        unique=True,
        partialFilterExpression={"payment_id": {"$type": "string"}},
    )
