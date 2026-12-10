"""FastAPI application entrypoint mounting FastMCP at /mcp with auth & billing."""

import sys
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Header
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.middleware.wsgi import WSGIMiddleware

from database import close_db, connect_db
from mcp_server import mcp
from middleware import McpAuthMiddleware
from routes.auth import router as auth_router
from routes.billing import router as billing_router

load_dotenv()

limiter = Limiter(key_func=get_remote_address)
mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_db()
    async with mcp.session_manager.run():
        yield
    await close_db()


app = FastAPI(
    title="Hospital MCP Platform",
    version="1.0.0",
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(McpAuthMiddleware)
app.include_router(auth_router)
app.include_router(billing_router)
app.mount("/mcp", mcp_app)

_HOSPITAL_MCP_DIR = Path(__file__).resolve().parent / "hospital-mcp"
if _HOSPITAL_MCP_DIR.exists():
    if str(_HOSPITAL_MCP_DIR) not in sys.path:
        sys.path.insert(0, str(_HOSPITAL_MCP_DIR))
    try:
        from web.app import create_app as create_hospital_web_app

        app.mount("/hospital", WSGIMiddleware(create_hospital_web_app()))
    except Exception:
        pass


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/")
async def root() -> RedirectResponse:
    return RedirectResponse(url="/portal")


@app.get("/portal", response_class=HTMLResponse)
async def portal() -> HTMLResponse:
    portal_path = Path(__file__).resolve().parent / "ui" / "portal.html"
    return HTMLResponse(content=portal_path.read_text(encoding="utf-8"))


@app.get("/auth/appointments")
async def my_appointments(authorization: str | None = Header(default=None)) -> list[dict]:
    """Return appointments booked by the authenticated user."""
    import jwt as pyjwt
    from fastapi import HTTPException
    from database import get_db
    from security import decode_jwt_token

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated.")
    try:
        payload = decode_jwt_token(authorization[7:].strip(), expected_purpose="access")
        user_id = payload["sub"]
    except (pyjwt.PyJWTError, KeyError):
        raise HTTPException(status_code=401, detail="Invalid or expired token.")

    db = get_db()
    items = []
    cursor = db.appointments.find({"user_id": user_id}, {"_id": 0}).sort("created_at", -1).limit(50)
    async for doc in cursor:
        items.append(doc)
    return items


class PublicChatRequest(BaseModel):
    message: str


@app.get("/public/doctors")
async def public_doctors() -> list[dict]:
    """Return public doctor availability from the seeded hospital database."""
    from database import get_db

    db = get_db()
    docs = []
    cursor = db.doctors.find(
        {},
        {"_id": 0, "name": 1, "department": 1, "specialty": 1, "available": 1, "schedule": 1},
    ).limit(25)
    async for d in cursor:
        docs.append(d)
    return docs


from dependencies import get_current_user


@app.get("/doctor/appointments")
async def doctor_appointments(user: dict = Depends(get_current_user)) -> list[dict]:
    """Return appointments for a logged-in doctor."""
    from bson import ObjectId
    from database import get_db

    if user.get("role") != "doctor":
        raise HTTPException(status_code=403, detail="Doctor role required.")

    db = get_db()
    cursor = db.appointments.find({}, {"_id": 0}).sort("slot_start", 1).limit(50)
    docs = []
    async for a in cursor:
        docs.append({k: (str(v) if isinstance(v, ObjectId) else v) for k, v in a.items()})
    return docs


@app.get("/public/doctors/{doctor_name}/slots")
async def public_doctor_slots(doctor_name: str, date: str | None = None) -> dict:
    """Return 1-hour slots (09:00-17:00 UTC) for a doctor on a given date (YYYY-MM-DD), showing availability."""
    from datetime import datetime, timedelta, timezone
    from database import get_db

    target_date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        day_start = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD.")

    day_end = day_start + timedelta(days=1)
    db = get_db()
    booked_cursor = db.appointments.find(
        {
            "doctor_name": {"$regex": f"^{doctor_name}$", "$options": "i"},
            "status": "booked",
            "slot_start": {"$lt": day_end, "$gte": day_start - timedelta(hours=1)},
        },
        {"_id": 0, "slot_start": 1, "slot_end": 1},
    )
    booked_ranges = []
    async for b in booked_cursor:
        s = b["slot_start"]
        if s.tzinfo is None:
            s = s.replace(tzinfo=timezone.utc)
        e = b.get("slot_end") or (s + timedelta(hours=1))
        if e.tzinfo is None:
            e = e.replace(tzinfo=timezone.utc)
        booked_ranges.append((s, e))

    slots = []
    for hour in range(9, 17):
        s_start = day_start.replace(hour=hour, minute=0, second=0, microsecond=0)
        s_end = s_start + timedelta(hours=1)
        is_booked = any(b_start < s_end and b_end > s_start for b_start, b_end in booked_ranges)
        slots.append({
            "start": s_start.strftime("%H:%M"),
            "end": s_end.strftime("%H:%M"),
            "available": not is_booked,
        })

    return {"doctor_name": doctor_name, "date": target_date, "slot_duration_minutes": 60, "slots": slots}


@app.post("/public/chat")
async def public_chat(
    body: PublicChatRequest,
    authorization: str | None = Header(default=None),
) -> dict:
    """Chat endpoint: public for doctor availability, and books appointments when logged in."""
    from typing import Optional
    import jwt as pyjwt
    from security import decode_jwt_token

    logged_in_user_id: Optional[str] = None
    if authorization and authorization.lower().startswith("bearer "):
        try:
            payload = decode_jwt_token(authorization[7:].strip(), expected_purpose="access")
            logged_in_user_id = payload.get("sub")
        except pyjwt.PyJWTError:
            logged_in_user_id = None

    q = body.message.strip().lower()
    doctors = await public_doctors()
    if not doctors:
        return {"reply": "No doctors are currently listed in the database. Please seed the hospital data first."}

    # Require an active API key before booking or cancelling appointments
    if logged_in_user_id and ("cancel" in q or any(w in q for w in ("book", "appointment", "reserve"))):
        from bson import ObjectId
        from database import get_db

        has_key = await get_db().api_keys.find_one(
            {"user_id": ObjectId(logged_in_user_id), "is_active": True}
        )
        if not has_key:
            return {
                "reply": "Please create an active API key under 'API Keys' in the sidebar before booking or cancelling appointments."
            }

    # Handle cancellation intent when logged in
    if logged_in_user_id and "cancel" in q:
        import re
        from datetime import datetime, timezone
        from database import get_db

        db = get_db()
        id_match = re.search(r"\b(APT-[A-Z0-9]+)\b", body.message, re.IGNORECASE)
        query_filter: dict = {"user_id": logged_in_user_id, "status": "booked"}
        if id_match:
            query_filter["appointment_id"] = id_match.group(1).upper()

        appt = await db.appointments.find_one(query_filter, sort=[("created_at", -1)])
        if not appt:
            return {"reply": "You have no active booked appointments to cancel."}

        reason_match = re.search(r"(?:reason\s*[:\-]?\s*|because\s+)(.+)$", body.message, re.IGNORECASE)
        if not reason_match:
            return {
                "reply": (
                    f"To cancel appointment {appt['appointment_id']} with {appt.get('doctor_name', 'your doctor')}, "
                    f"please provide a reason — e.g.: \"cancel {appt['appointment_id']} reason: schedule conflict\""
                )
            }

        reason_text = reason_match.group(1).strip()
        await db.appointments.update_one(
            {"_id": appt["_id"]},
            {"$set": {"status": "cancelled", "cancel_reason": reason_text, "cancelled_at": datetime.now(timezone.utc)}},
        )
        return {
            "reply": f"Appointment {appt['appointment_id']} with {appt.get('doctor_name', 'your doctor')} has been cancelled (Reason: {reason_text})."
        }

    # Handle booking intent when logged in
    if logged_in_user_id and any(w in q for w in ("book", "appointment", "reserve")):
        import re
        from datetime import datetime, timezone
        import uuid
        from database import get_db

        matched_doc = next(
            (d for d in doctors if d.get("name", "").lower() in q or any(
                part in q for part in d.get("name", "").lower().split() if len(part) > 3
            )),
            doctors[0],
        )
        doctor_id = matched_doc.get("staff_id") or matched_doc.get("name")
        db = get_db()

        # Prevent duplicate active booking with the same doctor on the same account
        existing = await db.appointments.find_one({
            "user_id": logged_in_user_id,
            "doctor_id": doctor_id,
            "status": "booked",
        })
        if existing:
            return {
                "reply": (
                    f"You already have an active appointment ({existing.get('appointment_id')}) "
                    f"with {matched_doc.get('name')}. Please complete or cancel it before booking another."
                )
            }

        # Require date (YYYY-MM-DD or DD-MM-YYYY) and time (HH:MM or e.g. 1pm / 1:30pm) before booking
        date_iso = None
        m_ymd = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", body.message)
        m_dmy = re.search(r"\b(\d{2})[-/](\d{2})[-/](\d{4})\b", body.message)
        if m_ymd:
            date_iso = f"{m_ymd.group(1)}-{m_ymd.group(2)}-{m_ymd.group(3)}"
        elif m_dmy:
            date_iso = f"{m_dmy.group(3)}-{m_dmy.group(2)}-{m_dmy.group(1)}"
        time_match = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", body.message, re.IGNORECASE)
        # Ensure we didn't match a year/day number by requiring either ':' or 'am/pm'
        time_24 = None
        for m in re.finditer(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", body.message, re.IGNORECASE):
            hr, mn, ampm = m.group(1), m.group(2), m.group(3)
            if mn is None and ampm is None:
                continue
            h = int(hr)
            m_val = int(mn or "0")
            if ampm:
                if ampm.lower() == "pm" and h < 12:
                    h += 12
                elif ampm.lower() == "am" and h == 12:
                    h = 0
            if 0 <= h <= 23 and 0 <= m_val <= 59:
                time_24 = f"{h:02d}:{m_val:02d}"
                break

        if not date_iso or not time_24:
            return {
                "reply": (
                    f"To book with {matched_doc.get('name')}, please provide the date (YYYY-MM-DD or DD-MM-YYYY), "
                    "time (e.g. 10:30 or 1pm), and your name/reason — e.g.: "
                    f"\"book with {matched_doc.get('name')} on 2026-12-10 at 1pm for John Doe\""
                )
            }

        try:
            slot_dt = datetime.strptime(f"{date_iso} {time_24}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            return {"reply": "Invalid date or time format. Please use YYYY-MM-DD (or DD-MM-YYYY) and HH:MM (e.g. 2026-12-10 1pm)."}

        from bson import ObjectId
        from datetime import timedelta

        slot_end = slot_dt + timedelta(hours=1)
        conflict = await db.appointments.find_one({
            "doctor_name": matched_doc.get("name"),
            "status": "booked",
            "slot_start": {"$lt": slot_end, "$gt": slot_dt - timedelta(hours=1)},
        })
        if conflict:
            return {
                "reply": (
                    f"{matched_doc.get('name')} is not available for the 1-hour slot starting at "
                    f"{date_iso} {time_24} (already booked). Please choose another time."
                )
            }

        appt_id = f"APT-{uuid.uuid4().hex[:8].upper()}"
        now_utc = datetime.now(timezone.utc)
        pay_now = any(kw in q for kw in ("pay now", "pay during", "pay upfront"))
        payment_timing = "pay_now" if pay_now else "pay_after"
        await db.appointments.insert_one({
            "appointment_id": appt_id,
            "user_id": logged_in_user_id,
            "doctor_id": doctor_id,
            "doctor_name": matched_doc.get("name"),
            "department": matched_doc.get("department") or matched_doc.get("specialty"),
            "slot_start": slot_dt,
            "slot_end": slot_end,
            "notes": body.message,
            "status": "booked",
            "payment_status": "unpaid",
            "payment_timing": payment_timing,
            "created_at": now_utc,
        })
        await db.usage_logs.insert_one({
            "user_id": ObjectId(logged_in_user_id),
            "api_key_id": None,
            "endpoint_or_tool": "portal_book_appointment",
            "timestamp": now_utc,
        })
        payment_note = (
            "You chose to pay now — you can complete payment from the Appointments tab."
            if pay_now
            else "You can pay now or after your appointment from the Appointments tab."
        )
        return {
            "reply": (
                f"Appointment booked! Confirmation ID: {appt_id} with {matched_doc.get('name')} "
                f"on {date_iso} at {time_24}. {payment_note}"
            ),
            "appointment_id": appt_id,
            "payment_timing": payment_timing,
        }

    # Match by specialty/department/name keywords in the user's message
    matches = [
        d for d in doctors
        if any(
            word in f"{d.get('name', '')} {d.get('department', '')} {d.get('specialty', '')}".lower()
            for word in q.split()
            if len(word) > 3
        )
    ]
    suffix = (
        " You are logged in — type 'book with <doctor name>' to book an appointment."
        if logged_in_user_id
        else " Log in above to book an appointment or use MCP tools."
    )
    if matches:
        summary = ", ".join(
            f"{d.get('name', 'Doctor')} ({d.get('department') or d.get('specialty') or 'General'})"
            for d in matches[:5]
        )
        return {"reply": f"Matching doctors: {summary}.{suffix}"}

    if any(w in q for w in ("doctor", "available", "availability", "schedule", "slot", "need", "find", "book")):
        summary = ", ".join(
            f"{d.get('name', 'Doctor')} ({d.get('department') or d.get('specialty') or 'General'})"
            for d in doctors[:5]
        )
        return {"reply": f"Available doctors: {summary}.{suffix}"}

    return {
        "reply": f"Welcome to Hospital MCP! Ask about a specialty (e.g. 'cardiologist') or doctor availability.{suffix}"
    }
