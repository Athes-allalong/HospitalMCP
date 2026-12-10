"""Authentication, email verification, and API key management routes."""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from bson import ObjectId
from bson.errors import InvalidId
from email_validator import EmailNotValidError, validate_email
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from database import get_db
from email_service import send_verification_email
from models import (
    ApiKeyInfo,
    CreateApiKeyRequest,
    CreateApiKeyResponse,
    LoginRequest,
    SignupRequest,
    SignupResponse,
    TokenResponse,
    UserProfileResponse,
    VerifyEmailResponse,
)
from security import (
    create_jwt_token,
    decode_jwt_token,
    generate_api_key,
    hash_password,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])
bearer_scheme = HTTPBearer(auto_error=False)

ACCESS_TOKEN_TTL_SECONDS = 3600
VERIFICATION_TOKEN_TTL_HOURS = 24
SIGNUP_BONUS_CREDITS = 20


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> dict:
    """Authenticate an account session via Bearer access JWT."""
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header.",
        )
    try:
        payload = decode_jwt_token(credentials.credentials, expected_purpose="access")
        user_id = ObjectId(payload["sub"])
    except (jwt.PyJWTError, InvalidId, KeyError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired access token.",
        )

    db = get_db()
    user = await db.users.find_one({"_id": user_id})
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found.",
        )
    return user


async def get_verified_user(user: Annotated[dict, Depends(get_current_user)]) -> dict:
    """Require that the authenticated user has verified their email."""
    if not user.get("is_email_verified"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email verification is required.",
        )
    return user


@router.post("/signup", response_model=SignupResponse, status_code=status.HTTP_201_CREATED)
async def signup(body: SignupRequest, background_tasks: BackgroundTasks) -> SignupResponse:
    check_deliverability = os.getenv("CHECK_EMAIL_DELIVERABILITY", "0") == "1"
    try:
        validated = await asyncio.to_thread(
            validate_email,
            body.email,
            check_deliverability=check_deliverability,
        )
        normalized_email = validated.normalized.lower()
    except EmailNotValidError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    auto_verify = os.getenv("AUTO_VERIFY_ON_SIGNUP", "0") == "1" or not os.getenv("SMTP_USER")
    db = get_db()
    spec_val = body.specialization.strip() if body.specialization else None
    user_doc = {
        "email": normalized_email,
        "username": body.username.strip(),
        "password_hash": hash_password(body.password),
        "is_email_verified": auto_verify,
        "tier": "free",
        "role": body.role,
        "specialization": spec_val,
        "created_at": _utcnow(),
    }
    try:
        result = await db.users.insert_one(user_doc)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    if body.role == "doctor":
        await db.doctors.insert_one({
            "name": body.username.strip(),
            "specialty": spec_val or "General",
            "department": spec_val or "General",
            "available": True,
            "schedule": "09:00 - 17:00 UTC",
            "user_id": str(result.inserted_id),
        })

    if auto_verify:
        return SignupResponse(
            message="Account created and auto-verified. You can log in now.",
            email=normalized_email,
        )

    token = create_jwt_token(
        subject=str(result.inserted_id),
        purpose="email_verification",
        expires_delta=timedelta(hours=VERIFICATION_TOKEN_TTL_HOURS),
    )
    base_url = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
    verification_url = f"{base_url}/auth/verify-email?token={token}"
    background_tasks.add_task(send_verification_email, normalized_email, verification_url)

    return SignupResponse(
        message="Account created. Please check your email to verify your address.",
        email=normalized_email,
    )


@router.get("/verify-email", response_model=VerifyEmailResponse)
async def verify_email(token: str = Query(..., min_length=10)) -> VerifyEmailResponse:
    try:
        payload = decode_jwt_token(token, expected_purpose="email_verification")
        user_id = ObjectId(payload["sub"])
    except (jwt.PyJWTError, InvalidId, KeyError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token.",
        )

    db = get_db()
    updated = await db.users.find_one_and_update(
        {"_id": user_id, "is_email_verified": False},
        {"$set": {"is_email_verified": True}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is not None:
        return VerifyEmailResponse(
            message="Email verified.",
        )

    existing = await db.users.find_one({"_id": user_id})
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    return VerifyEmailResponse(
        message="Email is already verified.",
    )


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest) -> TokenResponse:
    normalized_email = body.email.strip().lower()
    db = get_db()
    user = await db.users.find_one({"email": normalized_email})
    if not user or not verify_password(body.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    token = create_jwt_token(
        subject=str(user["_id"]),
        purpose="access",
        expires_delta=timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS),
    )
    return TokenResponse(access_token=token, expires_in=ACCESS_TOKEN_TTL_SECONDS)


@router.get("/me", response_model=UserProfileResponse)
async def get_me(user: Annotated[dict, Depends(get_current_user)]) -> UserProfileResponse:
    return UserProfileResponse(
        id=str(user["_id"]),
        email=user["email"],
        username=user.get("username"),
        is_email_verified=user["is_email_verified"],
        tier=user["tier"],
        role=user.get("role", "patient"),
        specialization=user.get("specialization"),
        created_at=user["created_at"],
    )


@router.post("/api-keys", response_model=CreateApiKeyResponse, status_code=status.HTTP_201_CREATED)
async def create_api_key(
    body: CreateApiKeyRequest,
    user: Annotated[dict, Depends(get_verified_user)],
) -> CreateApiKeyResponse:
    db = get_db()
    existing_active = await db.api_keys.find_one(
        {"user_id": user["_id"], "is_active": True}
    )
    if existing_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You already have an active API key. Revoke it before creating a new one.",
        )

    raw_key, key_hash, key_prefix = generate_api_key()
    created_at = _utcnow()
    doc = {
        "user_id": user["_id"],
        "name": body.name,
        "key_hash": key_hash,
        "key_prefix": key_prefix,
        "is_active": True,
        "last_used_at": None,
        "created_at": created_at,
    }
    result = await db.api_keys.insert_one(doc)
    return CreateApiKeyResponse(
        id=str(result.inserted_id),
        name=body.name,
        key_prefix=key_prefix,
        api_key=raw_key,
        created_at=created_at,
    )


@router.get("/api-keys", response_model=list[ApiKeyInfo])
async def list_api_keys(user: Annotated[dict, Depends(get_current_user)]) -> list[ApiKeyInfo]:
    db = get_db()
    cursor = db.api_keys.find({"user_id": user["_id"]}).sort("created_at", -1)
    keys = []
    async for doc in cursor:
        keys.append(
            ApiKeyInfo(
                id=str(doc["_id"]),
                name=doc["name"],
                key_prefix=doc["key_prefix"],
                is_active=doc["is_active"],
                last_used_at=doc.get("last_used_at"),
                created_at=doc["created_at"],
            )
        )
    return keys


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(
    key_id: str,
    user: Annotated[dict, Depends(get_current_user)],
) -> None:
    try:
        oid = ObjectId(key_id)
    except InvalidId:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid key ID.")

    db = get_db()
    result = await db.api_keys.update_one(
        {"_id": oid, "user_id": user["_id"]},
        {"$set": {"is_active": False}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found.")
