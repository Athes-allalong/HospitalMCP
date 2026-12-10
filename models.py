"""Pydantic request and response schemas for auth, API keys, and billing."""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


RoleType = Literal["patient", "front_desk", "nurse", "doctor", "billing", "hospital_admin"]


class SignupRequest(BaseModel):
    email: str
    password: str = Field(min_length=8, max_length=128)
    username: str = Field(min_length=2, max_length=64)
    role: RoleType = "patient"
    specialization: Optional[str] = Field(default=None, max_length=128)


class SignupResponse(BaseModel):
    message: str
    email: str


class LoginRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class VerifyEmailResponse(BaseModel):
    message: str


class CreateApiKeyRequest(BaseModel):
    name: str = Field(default="default", min_length=1, max_length=64)


class CreateApiKeyResponse(BaseModel):
    id: str
    name: str
    key_prefix: str
    api_key: str  # Returned once at creation time
    created_at: datetime


class ApiKeyInfo(BaseModel):
    id: str
    name: str
    key_prefix: str
    is_active: bool
    last_used_at: Optional[datetime] = None
    created_at: datetime


class UserProfileResponse(BaseModel):
    id: str
    email: str
    username: Optional[str] = None
    is_email_verified: bool
    tier: Literal["free", "pro", "enterprise"]
    role: RoleType = "patient"
    specialization: Optional[str] = None
    created_at: datetime


class CreatePaymentLinkResponse(BaseModel):
    order_ref: str
    payment_link_id: str
    short_url: str
    amount_paise: int
    currency: str
