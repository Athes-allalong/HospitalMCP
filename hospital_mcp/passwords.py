"""Passwords for AUTH_MODE=local (offline sign-in). PBKDF2-SHA256 from the standard library, salted,
600,000 iterations; only the hash is stored. Comparison is constant-time."""
import base64
import os
import hashlib
import hmac
import secrets
import string

ITERATIONS = 600_000
MIN_LENGTH = 8


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode(), base64.b64decode(salt), int(iters))
        return hmac.compare_digest(dk, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def check_strength(password: str) -> None:
    from .errors import Codes, HospitalError
    if not isinstance(password, str) or len(password) < MIN_LENGTH:
        raise HospitalError(Codes.INVALID_INPUT, f"Password must be at least {MIN_LENGTH} characters.")
    if password.isdigit() or password.isalpha():
        raise HospitalError(Codes.INVALID_INPUT, "Use letters and numbers (or symbols) in the password.")


def temporary_password() -> str:
    """Readable one-time password, e.g. 'tulip-4827-river'."""
    words = ["tulip", "river", "maple", "coral", "amber", "cedar", "lotus", "pearl", "delta", "mango", "orbit", "zebra"]
    return f"{secrets.choice(words)}-{''.join(secrets.choice(string.digits) for _ in range(4))}-{secrets.choice(words)}"


def local_auth() -> bool:
    """True when this installation signs people in with its own passwords (AUTH_MODE=local)."""
    return os.getenv("AUTH_MODE", "dev").lower() == "local"


DEMO_PASSWORD = "Hospital@123"
_demo_hash = None


def demo_hash() -> str:
    """Hash of the demo password for seeded accounts (computed once per process)."""
    global _demo_hash
    if _demo_hash is None:
        _demo_hash = hash_password(DEMO_PASSWORD)
    return _demo_hash
