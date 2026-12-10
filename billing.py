"""Razorpay payment link creation and idempotent webhook processing."""

import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Annotated

import razorpay
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pymongo import ReturnDocument

from database import get_db
from models import CreatePaymentLinkResponse
from routes.auth import get_verified_user

router = APIRouter(prefix="/billing", tags=["billing"])


def _get_razorpay_client() -> razorpay.Client:
    key_id = os.getenv("RAZORPAY_KEY_ID", "")
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "")
    if not key_id or not key_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Razorpay is not configured.",
        )
    return razorpay.Client(auth=(key_id, key_secret))


def _pro_plan_config() -> tuple[int, str]:
    amount = int(os.getenv("PRO_PLAN_PRICE_PAISE", "49900"))
    currency = os.getenv("PRO_PLAN_CURRENCY", "INR")
    return amount, currency


@router.post("/create-link", response_model=CreatePaymentLinkResponse)
async def create_payment_link(
    user: Annotated[dict, Depends(get_verified_user)],
) -> CreatePaymentLinkResponse:
    amount_paise, currency = _pro_plan_config()
    order_ref = f"ord_{uuid.uuid4().hex}"
    now = datetime.now(timezone.utc)

    db = get_db()
    await db.billing_orders.insert_one(
        {
            "user_id": user["_id"],
            "order_ref": order_ref,
            "provider_link_id": None,
            "payment_id": None,
            "expected_amount": amount_paise,
            "currency": currency,
            "status": "pending",
            "created_at": now,
            "completed_at": None,
        }
    )

    rzp = _get_razorpay_client()
    payload = {
        "amount": amount_paise,
        "currency": currency,
        "description": "Hospital MCP Pro Upgrade",
        "reference_id": order_ref,
        "customer": {"email": user["email"]},
        "notes": {"order_ref": order_ref, "user_id": str(user["_id"])},
    }
    link = await asyncio.to_thread(rzp.payment_link.create, payload)

    await db.billing_orders.update_one(
        {"order_ref": order_ref},
        {"$set": {"provider_link_id": link["id"]}},
    )

    return CreatePaymentLinkResponse(
        order_ref=order_ref,
        payment_link_id=link["id"],
        short_url=link["short_url"],
        amount_paise=amount_paise,
        currency=currency,
    )


@router.post("/appointment/{appointment_id}/pay", response_model=CreatePaymentLinkResponse)
async def create_appointment_payment_link(
    appointment_id: str,
    user: Annotated[dict, Depends(get_verified_user)],
) -> CreatePaymentLinkResponse:
    """Create a Razorpay payment link for a booked or completed appointment."""
    db = get_db()
    appt = await db.appointments.find_one(
        {"appointment_id": appointment_id, "user_id": str(user["_id"])}
    )
    if not appt:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Appointment not found.",
        )
    if appt.get("status") == "cancelled":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot pay for a cancelled appointment.",
        )
    if appt.get("payment_status") == "paid":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Appointment is already paid.",
        )

    amount_paise = int(os.getenv("APPOINTMENT_FEE_PAISE", "50000"))
    currency = os.getenv("PRO_PLAN_CURRENCY", "INR")
    order_ref = f"apt_{uuid.uuid4().hex}"
    now = datetime.now(timezone.utc)

    await db.billing_orders.insert_one(
        {
            "user_id": user["_id"],
            "appointment_id": appointment_id,
            "order_ref": order_ref,
            "provider_link_id": None,
            "payment_id": None,
            "expected_amount": amount_paise,
            "currency": currency,
            "status": "pending",
            "created_at": now,
            "completed_at": None,
        }
    )

    rzp = _get_razorpay_client()
    payload = {
        "amount": amount_paise,
        "currency": currency,
        "description": f"Hospital Appointment Payment ({appointment_id})",
        "reference_id": order_ref,
        "customer": {"email": user["email"]},
        "notes": {
            "order_ref": order_ref,
            "user_id": str(user["_id"]),
            "appointment_id": appointment_id,
        },
    }
    link = await asyncio.to_thread(rzp.payment_link.create, payload)

    await db.billing_orders.update_one(
        {"order_ref": order_ref},
        {"$set": {"provider_link_id": link["id"]}},
    )

    return CreatePaymentLinkResponse(
        order_ref=order_ref,
        payment_link_id=link["id"],
        short_url=link["short_url"],
        amount_paise=amount_paise,
        currency=currency,
    )


@router.post("/webhook")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: Annotated[str | None, Header()] = None,
) -> dict:
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
    if not webhook_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Razorpay webhook secret is not configured.",
        )
    if not x_razorpay_signature:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing X-Razorpay-Signature header.",
        )

    raw_body = await request.body()
    raw_text = raw_body.decode("utf-8")

    try:
        razorpay.Utility.verify_webhook_signature(
            raw_text, x_razorpay_signature, webhook_secret
        )
    except razorpay.errors.SignatureVerificationError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid webhook signature.",
        )

    event = json.loads(raw_text)
    event_type = event.get("event")

    if event_type == "payment_link.paid":
        pl_entity = event["payload"]["payment_link"]["entity"]
        pay_entity = event["payload"]["payment"]["entity"]
        order_ref = pl_entity.get("reference_id")
        payment_id = pay_entity.get("id")
        paid_amount = pay_entity.get("amount")
        paid_currency = pay_entity.get("currency")
        paid_status = pl_entity.get("status")
        if paid_status != "paid":
            return {"status": "ignored", "reason": "payment_link not paid"}
    elif event_type == "payment.captured":
        pay_entity = event["payload"]["payment"]["entity"]
        order_ref = (pay_entity.get("notes") or {}).get("order_ref")
        payment_id = pay_entity.get("id")
        paid_amount = pay_entity.get("amount")
        paid_currency = pay_entity.get("currency")
        if pay_entity.get("status") != "captured" or not order_ref:
            return {"status": "ignored", "reason": "unmapped or uncaptured payment"}
    else:
        return {"status": "ignored", "event": event_type}

    if not order_ref or not payment_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing order reference or payment ID.",
        )

    db = get_db()
    order = await db.billing_orders.find_one({"order_ref": order_ref})
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Billing order not found.",
        )

    if paid_amount != order["expected_amount"] or paid_currency != order["currency"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payment amount or currency mismatch.",
        )

    # Atomically claim the pending order once so duplicate events never double-process
    claimed = await db.billing_orders.find_one_and_update(
        {"_id": order["_id"], "status": "pending"},
        {
            "$set": {
                "status": "completed",
                "payment_id": payment_id,
                "completed_at": datetime.now(timezone.utc),
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if claimed is None:
        return {"status": "already_processed", "order_ref": order_ref}

    if order.get("appointment_id"):
        await db.appointments.update_one(
            {"appointment_id": order["appointment_id"]},
            {
                "$set": {
                    "payment_status": "paid",
                    "payment_id": payment_id,
                    "paid_at": datetime.now(timezone.utc),
                }
            },
        )
    else:
        # Upgrade free -> pro without downgrading enterprise
        await db.users.update_one(
            {"_id": order["user_id"], "tier": "free"},
            {"$set": {"tier": "pro"}},
        )

    return {
        "status": "completed",
        "order_ref": order_ref,
    }
