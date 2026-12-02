"""Command line: seeding, bootstrap and dev tokens.

    python -m hospital_mcp.cli seed [--admin-email you@gmail.com] [--platform-email you@gmail.com]
    python -m hospital_mcp.cli add-staff --hospital H001 --email you@gmail.com --role admin --subject ADM-002 --name "Your Name"
    python -m hospital_mcp.cli users
    python -m hospital_mcp.cli dev-token reception@dummyhospital.dev      (AUTH_MODE=dev only)

The first admin of a hospital is created here (or by a platform admin), never through MCP (plan s.5).
"""
import argparse
import sys
from datetime import datetime

from .authz import STAFF_ROLES
from .config import get_settings
from .db import get_db
from .identity import TokenVerifier


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="hospital_mcp.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed", help="(re)create the two demo hospitals with synthetic data")
    s.add_argument("--admin-email", help="make this e-mail the Dummy Hospital admin (for Auth0 sign-in)")
    s.add_argument("--platform-email", help="make this e-mail the platform admin")
    a = sub.add_parser("add-staff", help="add a staff login to a hospital")
    a.add_argument("--hospital", required=True)
    a.add_argument("--email", required=True)
    a.add_argument("--role", required=True, choices=STAFF_ROLES + ("platform_admin",))
    a.add_argument("--subject", required=True, help="staff code, e.g. ADM-002 (doctors: their staff_id)")
    a.add_argument("--name", default="")
    a.add_argument("--department")
    h = sub.add_parser("create-hospital", help="add a hospital (tenant) and its first admin")
    h.add_argument("--name", required=True)
    h.add_argument("--slug", required=True, help="public page address, e.g. city-care -> /h/city-care")
    h.add_argument("--admin-email", required=True)
    h.add_argument("--admin-name", default="Hospital Admin")
    for opt in ("tagline", "address", "phone", "visiting-hours"):
        h.add_argument(f"--{opt}")
    sub.add_parser("hospitals", help="list hospitals")
    sub.add_parser("users", help="list staff logins")
    pw = sub.add_parser("set-password", help="set a staff user's password (AUTH_MODE=local)")
    pw.add_argument("email")
    pw.add_argument("--password", help="omit to be asked (hidden)")
    t = sub.add_parser("dev-token", help="print a signed token for an e-mail (AUTH_MODE=dev or local)")
    t.add_argument("email")
    t.add_argument("--hours", type=int, default=8)
    args = ap.parse_args(argv)

    settings = get_settings()
    if args.cmd == "dev-token":
        print(TokenVerifier(settings).issue_dev_token(args.email, args.hours * 3600))
        return 0
    db = get_db()
    if args.cmd == "seed":
        from .seed import seed_all
        print(seed_all(db, admin_email=args.admin_email, platform_email=args.platform_email))
        print("Logins: python -m hospital_mcp.cli users")
    elif args.cmd == "add-staff":
        hid = None if args.role == "platform_admin" else args.hospital
        if hid and not db.hospitals.find_one({"hospital_id": hid}):
            print(f"No hospital {hid}", file=sys.stderr)
            return 1
        db.staff_users.insert_one({"hospital_id": hid, "subject": args.subject, "email": args.email.lower(),
                                   "name": args.name, "role": args.role, "department_id": args.department,
                                   "active": True, "auth_sub": None, "created_by": "cli",
                                   "created_at": datetime.now().replace(microsecond=0)})
        print(f"Added {args.email} as {args.role} at {hid or 'platform'}")
    elif args.cmd == "set-password":
        import getpass
        from .errors import HospitalError
        from .passwords import check_strength, hash_password
        if not db.staff_users.find_one({"email": args.email.lower()}):
            print(f"No staff user {args.email}", file=sys.stderr)
            return 1
        password = args.password or getpass.getpass("New password: ")
        try:
            check_strength(password)
        except HospitalError as e:
            print(e.message, file=sys.stderr)
            return 1
        db.staff_users.update_one({"email": args.email.lower()}, {"$set": {"password_hash": hash_password(password)}})
        print(f"Password set for {args.email}")
    elif args.cmd == "create-hospital":
        from .services.hospital_admin import SLUG_RE, clean_profile, insert_hospital, next_hospital_id
        if not SLUG_RE.match(args.slug) or db.hospitals.find_one({"slug": args.slug}):
            print("slug must be 3-40 lowercase letters/digits/'-' and not already used", file=sys.stderr)
            return 1
        if db.staff_users.find_one({"email": args.admin_email.lower()}):
            print("that admin e-mail is already registered", file=sys.stderr)
            return 1
        profile = clean_profile({"name": args.name, "tagline": args.tagline, "address": args.address,
                                 "phone": args.phone, "visiting_hours": args.visiting_hours}, require_name=True)
        hid = next_hospital_id(db)
        insert_hospital(db, hid, args.slug, profile, args.admin_email, args.admin_name, "cli",
                        datetime.now().replace(microsecond=0))
        print(f"Created {hid} '{args.name}' at /h/{args.slug}; admin {args.admin_email}")
    elif args.cmd == "hospitals":
        for h in db.hospitals.find().sort("hospital_id", 1):
            print(f"{h['hospital_id']:6} {'active' if h.get('active', True) else 'SUSPENDED':10} /h/{h['slug']:22} {h['name']}")
    elif args.cmd == "users":
        for u in db.staff_users.find().sort([("hospital_id", 1), ("role", 1)]):
            print(f"{u.get('hospital_id') or 'platform':9} {u['role']:15} {u['subject']:14} {u['email']:40} "
                  f"{'active' if u.get('active') else 'INACTIVE'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
