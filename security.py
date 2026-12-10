"""Security helpers: scrypt password hashing, JWT tokens, and API key generation."""

import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import jwt

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 64

API_KEY_PREFIX = "sk_live_"


def _get_jwt_secret() -> str:
    secret = os.getenv("JWT_SECRET", "")
    if not secret:
        raise RuntimeError("JWT_SECRET environment variable is not set.")
    return secret


def _get_jwt_issuer() -> str:
    return os.getenv("JWT_ISSUER", "hospital-mcp")


def hash_password(password: str) -> str:
    """Hash a password with a random 16-byte salt using hashlib.scrypt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored scrypt hash in constant time."""
    try:
        scheme, n_s, r_s, p_s, salt_hex, hash_hex = stored_hash.split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except (ValueError, TypeError):
        return False


def create_jwt_token(
    subject: str,
    purpose: str,
    expires_delta: timedelta,
    extra_claims: Optional[dict[str, Any]] = None,
) -> str:
    """Create a signed HS256 JWT with sub, purpose, iss, iat, and exp."""
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": subject,
        "purpose": purpose,
        "iss": _get_jwt_issuer(),
        "iat": now,
        "exp": now + expires_delta,
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, _get_jwt_secret(), algorithm="HS256")


def decode_jwt_token(token: str, expected_purpose: str) -> dict[str, Any]:
    """Decode and validate a JWT's signature, algorithm, issuer, expiry, and purpose."""
    payload = jwt.decode(
        token,
        _get_jwt_secret(),
        algorithms=["HS256"],
        issuer=_get_jwt_issuer(),
        options={"require": ["sub", "purpose", "iss", "iat", "exp"]},
    )
    if payload.get("purpose") != expected_purpose:
        raise jwt.InvalidTokenError("Invalid token purpose.")
    return payload


def generate_api_key() -> tuple[str, str, str]:
    """Generate a new API key, returning (raw_key, sha256_hex_hash, display_prefix)."""
    raw_key = f"{API_KEY_PREFIX}{secrets.token_hex(16)}"
    key_hash = hash_api_key(raw_key)
    key_prefix = raw_key[:14]  # e.g. sk_live_a1b2c3
    return raw_key, key_hash, key_prefix


def hash_api_key(raw_key: str) -> str:
    """Return the SHA-256 hex digest of a raw API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
