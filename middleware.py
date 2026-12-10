"""HTTP middleware for /mcp authentication, context propagation, and rate limiting."""

import contextvars
import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone

from bson import ObjectId
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from database import get_db
from security import hash_api_key


@dataclass(frozen=True)
class McpUserContext:
    user_id: ObjectId
    api_key_id: ObjectId
    email: str
    tier: str
    role: str = "patient"


current_mcp_user: contextvars.ContextVar[McpUserContext | None] = contextvars.ContextVar(
    "current_mcp_user",
    default=None,
)

# Simple in-memory sliding-window rate limiter per user_id (replace with Redis for multi-worker)
_rate_buckets: dict[str, deque[float]] = defaultdict(deque)


def _tier_limit_per_minute(tier: str) -> int:
    defaults = {
        "free": int(os.getenv("RATE_LIMIT_FREE_PER_MIN", "10")),
        "pro": int(os.getenv("RATE_LIMIT_PRO_PER_MIN", "60")),
        "enterprise": int(os.getenv("RATE_LIMIT_ENTERPRISE_PER_MIN", "300")),
    }
    return defaults.get(tier, defaults["free"])


def _is_rate_limited(user_id: str, tier: str) -> bool:
    limit = _tier_limit_per_minute(tier)
    now = time.monotonic()
    window_start = now - 60.0
    bucket = _rate_buckets[user_id]
    while bucket and bucket[0] < window_start:
        bucket.popleft()
    if len(bucket) >= limit:
        return True
    bucket.append(now)
    return False


class McpAuthMiddleware(BaseHTTPMiddleware):
    """Authenticate /mcp requests via Bearer API key and enforce tier rate limits."""

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        if path != "/mcp" and not path.startswith("/mcp/"):
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        if not auth_header.lower().startswith("bearer "):
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing or invalid Authorization Bearer API key."},
            )

        raw_key = auth_header[7:].strip()
        if not raw_key:
            return JSONResponse(status_code=401, content={"detail": "Empty API key."})

        db = get_db()
        key_doc = await db.api_keys.find_one(
            {"key_hash": hash_api_key(raw_key), "is_active": True}
        )
        if not key_doc:
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or revoked API key."},
            )

        user_doc = await db.users.find_one({"_id": key_doc["user_id"]})
        if not user_doc:
            return JSONResponse(status_code=401, content={"detail": "User not found."})

        if not user_doc.get("is_email_verified"):
            return JSONResponse(
                status_code=403,
                content={"detail": "Email verification is required."},
            )

        if _is_rate_limited(str(user_doc["_id"]), user_doc.get("tier", "free")):
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded for your tier."},
            )

        await db.api_keys.update_one(
            {"_id": key_doc["_id"]},
            {"$set": {"last_used_at": datetime.now(timezone.utc)}},
        )

        ctx = McpUserContext(
            user_id=user_doc["_id"],
            api_key_id=key_doc["_id"],
            email=user_doc["email"],
            tier=user_doc.get("tier", "free"),
            role=user_doc.get("role", "patient"),
        )
        request.state.mcp_user = ctx
        token = current_mcp_user.set(ctx)
        try:
            return await call_next(request)
        finally:
            current_mcp_user.reset(token)
