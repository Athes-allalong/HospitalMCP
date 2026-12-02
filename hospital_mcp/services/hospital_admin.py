"""Admin tools (one hospital) and platform tools (onboarding hospitals).

The two-phase admin business rules live in services/admin.py (AdminService); this module binds
them to the caller's hospital and adds the read-only admin tools.
"""
import re
from datetime import datetime, time, timedelta
from typing import Any, List, Optional

from ..authz import STAFF_ROLES, authorize
from ..db import DuplicateKeyError
from ..errors import Codes, HospitalError
from .admin import AdminService
from .common import bad, clean, parse_date
from ..passwords import hash_password, local_auth, temporary_password
from .pending import Plan, pending_for, two_phase


class TenantRepo:
    """admin.Repo over the caller's hospital (tenancy.TenantDB)."""

    def __init__(self, ctx):
        self.ctx, self.t = ctx, ctx.t

    def _insert(self, coll, doc: dict, what: str) -> None:
        try:
            coll.insert_one(doc)
        except DuplicateKeyError:
            raise HospitalError(Codes.DUPLICATE, f"{what} already exists.")

    def get_doctor(self, staff_id: str, include_inactive: bool = False) -> Optional[dict]:
        q: dict = {"staff_id": staff_id}
        if not include_inactive:
            q["active"] = {"$ne": False}
        return self.t.doctors.find_one(q)

    def insert_doctor(self, doc: dict) -> None:
        self._insert(self.t.doctors, doc, f"Doctor '{doc['staff_id']}'")

    def update_doctor(self, staff_id: str, fields: dict) -> None:
        self.t.doctors.update_one({"staff_id": staff_id}, {"$set": fields})

    def get_department(self, department_id: str) -> Optional[dict]:
        return self.t.departments.find_one({"department_id": department_id})

    def insert_department(self, doc: dict) -> None:
        self._insert(self.t.departments, doc, f"Department '{doc['department_id']}'")

    def update_department(self, department_id: str, fields: dict) -> None:
        self.t.departments.update_one({"department_id": department_id}, {"$set": fields})
        if "name" in fields:
            self.t.doctors.update_many({"department_id": department_id}, {"$set": {"department_name": fields["name"]}})
        if "head_staff_id" in fields:
            d = self.get_doctor(fields["head_staff_id"]) or {}
            self.t.departments.update_one({"department_id": department_id}, {"$set": {"head_name": d.get("name")}})

    def future_booked_appointments(self, doctor_id: str, after: datetime) -> List[dict]:
        return list(self.t.appointments.find({"doctor_id": doctor_id, "status": "booked",
                                              "slot_start": {"$gt": after}}).sort("slot_start", 1))

    def insert_leave(self, doc: dict) -> None:
        self.t.leaves.insert_one(doc)

    def get_staff_user(self, subject: str) -> Optional[dict]:
        return self.t.staff_users.find_one({"subject": subject})

    def insert_staff_user(self, doc: dict) -> None:
        self._insert(self.t.staff_users, doc, f"Staff user '{doc['subject']}' (or that e-mail)")

    def update_staff_user(self, subject: str, fields: dict) -> None:
        self.t.staff_users.update_one({"subject": subject}, {"$set": fields})

    def count_active_admins(self) -> int:
        return self.t.staff_users.count_documents({"role": "admin", "active": True})

    def revoke_tokens(self, subject: str) -> None:
        """Nothing to revoke: tokens are short-lived JWTs and every call re-checks staff_users.active."""

    def email_in_use(self, email: str) -> bool:
        return self.ctx.raw.staff_users.find_one({"email": email}) is not None


def admin_service(ctx) -> AdminService:
    def audit(ident, tool, target=None, **kw):
        ctx.audit(tool, target, **kw)
    return AdminService(TenantRepo(ctx), pending_for(ctx), audit, clock=ctx.clock)


# --------------------------------------------------------------------------
# Read-only admin tools
# --------------------------------------------------------------------------
def list_staff_users(ctx, role: Optional[str] = None, include_inactive: bool = False) -> dict:
    authorize(ctx.ident, "list_staff_users")
    q: dict = {}
    if role:
        if role not in STAFF_ROLES:
            raise bad(f"role must be one of {', '.join(STAFF_ROLES)}.")
        q["role"] = role
    if not include_inactive:
        q["active"] = True
    rows = ctx.t.staff_users.find(q).sort([("role", 1), ("subject", 1)])
    ctx.audit("list_staff_users")
    return {"staff_users": [clean({k: u.get(k) for k in ("subject", "name", "email", "role", "department_id",
                                                           "active", "created_at")}) for u in rows]}


def get_audit_log(ctx, actor: Optional[str] = None, tool: Optional[str] = None, date_from: Optional[str] = None,
                  date_to: Optional[str] = None, outcome: Optional[str] = None, limit: int = 50) -> dict:
    authorize(ctx.ident, "get_audit_log")
    if not 1 <= limit <= 200:
        raise bad("limit must be 1-200.")
    q: dict = {"hospital_id": ctx.ident.hospital_id}
    if actor:
        q["actor"] = actor
    if tool:
        q["tool"] = tool
    if outcome:
        q["outcome"] = outcome
    if date_from or date_to:
        rng: dict = {}
        if date_from:
            rng["$gte"] = datetime.combine(parse_date(date_from, "date_from"), time.min)
        if date_to:
            rng["$lt"] = datetime.combine(parse_date(date_to, "date_to") + timedelta(days=1), time.min)
        q["at"] = rng
    rows = list(ctx.raw.audit_log.find(q).sort("at", -1).limit(limit))
    return {"count": len(rows), "entries": clean(rows)}


def set_staff_password(ctx, subject: str, confirmation_id: Optional[str] = None) -> dict:
    """Admin (offline sign-in only): give a staff user a new one-time password, e.g. when they forgot theirs."""
    authorize(ctx.ident, "set_staff_password")
    if not local_auth():
        raise HospitalError(Codes.INVALID_INPUT, "Passwords are managed by the sign-in provider (Auth0), not here.")
    args = {"subject": subject}

    def prepare() -> Plan:
        u = ctx.t.staff_users.find_one({"subject": subject})
        if not u:
            raise HospitalError(Codes.NOT_FOUND, f"Staff user '{subject}' not found.")
        summary = {"action": "set_staff_password", "subject": subject, "email": u["email"],
                   "note": "Their current password stops working. You will see the new one once."}

        def apply():
            temp = temporary_password()
            ctx.t.staff_users.update_one({"subject": subject}, {"$set": {"password_hash": hash_password(temp)}})
            plan.reveal = {"temporary_password": temp, "note": f"New password for {u['email']}. Shown only once."}
            return None, {"subject": subject, "password": "reset"}
        plan = Plan(subject, summary, apply)
        return plan
    return two_phase(ctx, "set_staff_password", args, confirmation_id, prepare)


# --------------------------------------------------------------------------
# Platform tools: hospitals (tenants). platform_admin only; never a hospital admin.
# --------------------------------------------------------------------------
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])$")
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def list_hospitals(ctx) -> dict:
    authorize(ctx.ident, "list_hospitals")
    out = []
    for h in ctx.raw.hospitals.find().sort("name", 1):
        hid = h["hospital_id"]
        out.append({"hospital_id": hid, "name": h["name"], "slug": h["slug"], "active": h.get("active", True),
                    "staff_users": ctx.raw.staff_users.count_documents({"hospital_id": hid}),
                    "doctors": ctx.raw.doctors.count_documents({"hospital_id": hid})})
    return {"hospitals": out}


PROFILE_LIMITS = {"name": (3, 100), "tagline": (0, 150), "address": (0, 250), "phone": (0, 40), "email": (0, 100),
                  "visiting_hours": (0, 120), "emergency": (0, 200), "new_patient_info": (0, 500)}


def clean_profile(fields: dict, require_name: bool = False) -> dict:
    """Validate hospital profile fields (public information shown on the hospital's page and chatbot)."""
    out = {}
    unknown = set(fields) - set(PROFILE_LIMITS)
    if unknown:
        raise bad(f"Cannot change: {', '.join(sorted(unknown))}. Allowed: {', '.join(PROFILE_LIMITS)}.")
    for k, v in fields.items():
        if v is None:
            continue
        lo, hi = PROFILE_LIMITS[k]
        if not isinstance(v, str) or not lo <= len(v.strip()) <= hi:
            raise bad(f"{k} must be text of {lo}-{hi} characters.")
        out[k] = v.strip()
    if require_name and "name" not in out:
        raise bad("name is required.")
    return out


def insert_hospital(raw_db, hospital_id: str, slug: str, profile: dict, admin_email: str, admin_name: str,
                    created_by: str, now) -> Optional[str]:
    """Create a hospital (tenant) and its first admin. Used by the platform tool and by the CLI.
    With AUTH_MODE=local, returns the admin's one-time password (otherwise None)."""
    temp = temporary_password() if local_auth() else None
    raw_db.hospitals.insert_one({"hospital_id": hospital_id, "slug": slug, "active": True, **profile,
                                 "created_by": created_by, "created_at": now})
    raw_db.staff_users.insert_one({"hospital_id": hospital_id, "subject": "ADM-001", "email": admin_email.lower(),
                                   "name": (admin_name or "").strip(), "role": "admin", "department_id": None,
                                   "active": True, "auth_sub": None, "created_by": created_by, "created_at": now,
                                   **({"password_hash": hash_password(temp)} if temp else {})})
    return temp


def next_hospital_id(raw_db) -> str:
    n = raw_db.hospitals.count_documents({}) + 1
    while raw_db.hospitals.find_one({"hospital_id": f"H{n:03d}"}):
        n += 1
    return f"H{n:03d}"


def update_hospital_info(ctx, changes: dict) -> dict:
    """Admin: edit the public profile of their own hospital. Low risk: single step, before/after audited."""
    authorize(ctx.ident, "update_hospital_info")
    if not isinstance(changes, dict) or not changes:
        raise bad("changes must be a non-empty object.")
    upd = clean_profile(changes)
    if not upd:
        raise bad("No fields supplied.")
    h = ctx.raw.hospitals.find_one({"hospital_id": ctx.ident.hospital_id}) or {}
    before = {k: h.get(k) for k in upd}
    ctx.raw.hospitals.update_one({"hospital_id": ctx.ident.hospital_id}, {"$set": upd})
    ctx.audit("update_hospital_info", ctx.ident.hospital_id, before=before, after=upd)
    return {"hospital_id": ctx.ident.hospital_id, "updated": upd}


def create_hospital(ctx, name: str, slug: str, admin_email: str, admin_name: str, tagline: Optional[str] = None,
                    address: Optional[str] = None, phone: Optional[str] = None, visiting_hours: Optional[str] = None,
                    emergency: Optional[str] = None, confirmation_id: Optional[str] = None) -> dict:
    """Creates the tenant and its first admin (bootstrap, plan s.5). The admin then signs in and adds the rest."""
    authorize(ctx.ident, "create_hospital")
    args = {"name": name, "slug": slug, "admin_email": admin_email, "admin_name": admin_name, "tagline": tagline,
            "address": address, "phone": phone, "visiting_hours": visiting_hours, "emergency": emergency}

    def prepare() -> Plan:
        profile = clean_profile({"name": name, "tagline": tagline, "address": address, "phone": phone,
                                 "visiting_hours": visiting_hours, "emergency": emergency}, require_name=True)
        if not isinstance(slug, str) or not SLUG_RE.match(slug):
            raise bad("slug must be 3-40 lowercase letters, digits or '-', e.g. 'sunrise-clinic'.")
        if not EMAIL_RE.fullmatch(admin_email or ""):
            raise bad("admin_email is not valid.")
        if ctx.raw.hospitals.find_one({"slug": slug}):
            raise HospitalError(Codes.DUPLICATE, f"Slug '{slug}' is taken.")
        if ctx.raw.staff_users.find_one({"email": admin_email.lower()}):
            raise HospitalError(Codes.DUPLICATE, "That e-mail is already registered on the platform.")
        hid = next_hospital_id(ctx.raw)
        summary = {"action": "create_hospital", "hospital_id": hid, **profile, "slug": slug,
                   "first_admin": admin_email.lower()}

        def apply():
            temp = insert_hospital(ctx.raw, hid, slug, profile, admin_email, admin_name, ctx.ident.email, ctx.clock())
            if temp:
                plan.reveal = {"temporary_password": temp,
                               "note": f"First sign-in password for {admin_email}. Shown only once."}
            return None, summary
        plan = Plan(hid, summary, apply)
        return plan

    return _platform_two_phase(ctx, "create_hospital", args, confirmation_id, prepare)


def set_hospital_active(ctx, hospital_id: str, active: bool, confirmation_id: Optional[str] = None) -> dict:
    authorize(ctx.ident, "set_hospital_active")
    args = {"hospital_id": hospital_id, "active": active}

    def prepare() -> Plan:
        h = ctx.raw.hospitals.find_one({"hospital_id": hospital_id})
        if not h:
            raise HospitalError(Codes.NOT_FOUND, f"Hospital '{hospital_id}' not found.")
        summary = {"action": "set_hospital_active", "hospital": h["name"], "before": h.get("active", True),
                   "after": bool(active),
                   "note": "When inactive, none of this hospital's staff can sign in or call tools."}

        def apply():
            ctx.raw.hospitals.update_one({"hospital_id": hospital_id}, {"$set": {"active": bool(active)}})
            return {"active": h.get("active", True)}, {"active": bool(active)}
        return Plan(hospital_id, summary, apply)

    return _platform_two_phase(ctx, "set_hospital_active", args, confirmation_id, prepare)


class _PlatformCtx:
    """Platform admins have no hospital; their confirmations live under a reserved tenant id."""

    def __init__(self, ctx):
        from ..identity import Identity
        from ..tenancy import TenantDB
        self.__dict__.update(ctx.__dict__)
        self._ctx = ctx
        self.t = TenantDB(ctx.raw, "__platform__")
        self.ident = ctx.ident

    def audit(self, *a, **k):
        return self._ctx.audit(*a, **k)


def _platform_two_phase(ctx, tool, args, confirmation_id, prepare) -> dict:
    return two_phase(_PlatformCtx(ctx), tool, args, confirmation_id, prepare)
