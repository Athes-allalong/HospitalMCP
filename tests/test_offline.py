"""Offline mode: local password sign-in, one-time passwords, and the SQLite store shared by processes."""
import json
import multiprocessing as mp
import re
from dataclasses import replace
from datetime import datetime

import pytest

from hospital_mcp.db import ensure_indexes
from hospital_mcp.passwords import DEMO_PASSWORD, check_strength, hash_password, verify_password
from hospital_mcp.seed import seed_all
from hospital_mcp.sqlitedb import SqliteDatabase
from tests.conftest import ADMIN, RECEPTION, TODAY, call, two_step
from web.app import create_app


@pytest.fixture
def local(monkeypatch, settings):
    monkeypatch.setenv("AUTH_MODE", "local")
    return replace(settings, auth_mode="local", web_secret="test-secret-" + "x" * 40)


@pytest.fixture
def client(db, local, clock):
    app = create_app(db=db, settings=local, clock=clock)
    app.config["TESTING"] = True
    return app.test_client()


def csrf(client):
    client.get("/login")
    with client.session_transaction() as s:
        return s["csrf"]


def sign_in(client, email, password):
    return client.post("/login/local", data={"csrf": csrf(client), "email": email, "password": password})


def test_password_hashing():
    h = hash_password("tulip-4827-river", iterations=1000)
    assert verify_password("tulip-4827-river", h) and not verify_password("wrong", h)
    assert not verify_password("x", "") and not verify_password("x", "garbage")
    for weak in ("short1", "onlyletters", "1234567890"):
        with pytest.raises(Exception):
            check_strength(weak)


def test_local_sign_in(client):
    assert b'type="password"' in client.get("/login").data           # a real password form, not a user list
    assert client.post("/login/dev", data={"email": ADMIN}).status_code == 404
    r = sign_in(client, RECEPTION, "wrong-password1")
    assert r.headers["Location"].endswith("/login")
    r = sign_in(client, RECEPTION, DEMO_PASSWORD)
    assert r.status_code == 302 and client.get("/appointments").status_code == 200


def test_lockout_after_repeated_failures(client):
    for _ in range(5):
        sign_in(client, ADMIN, "nope-nope-1")
    r = sign_in(client, ADMIN, DEMO_PASSWORD)                         # even the right password is refused now
    assert client.get("/admin").status_code == 302


def test_new_staff_get_a_one_time_password_that_is_never_logged(client, db):
    sign_in(client, ADMIN, DEMO_PASSWORD)
    token = csrf(client)
    r = client.post("/actions/create_staff_user", data={"csrf": token, "subject": "REC-009", "name": "Desk Nine",
                                                        "email": "desk9@dummyhospital.dev", "role": "receptionist"})
    pid = re.search(rb"/actions/confirm/([0-9a-f]+)", r.data).group(1).decode()
    page = client.post(f"/actions/confirm/{pid}", data={"csrf": token, "decision": "confirm"},
                       follow_redirects=True).get_data(as_text=True)
    temp = re.search(r"One-time password: ([a-z]+-\d{4}-[a-z]+)", page).group(1)
    assert temp not in json.dumps(list(db.audit_log.find({})), default=str)
    client.get("/logout")
    assert sign_in(client, "desk9@dummyhospital.dev", temp).status_code == 302
    assert client.get("/appointments").status_code == 200


def test_admin_reset_and_self_service_change(client, db, as_user):
    res = two_step(as_user(ADMIN), "set_staff_password", subject="REC-001")
    temp = res["temporary_password"]
    assert not verify_password(DEMO_PASSWORD, db.staff_users.find_one({"email": RECEPTION})["password_hash"])
    sign_in(client, RECEPTION, temp)
    token = csrf(client)
    client.post("/account", data={"csrf": token, "current": temp, "new": "Better-pass-42", "repeat": "Better-pass-42"})
    assert verify_password("Better-pass-42", db.staff_users.find_one({"email": RECEPTION})["password_hash"])
    assert b"Bearer" in client.get("/account").data                    # MCP token for local clients


def test_password_reset_is_refused_when_auth0_manages_passwords(as_user, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "auth0")
    with pytest.raises(Exception):
        call(as_user(ADMIN), "set_staff_password", subject="REC-001")


# ---------------------------------------------------------------- SQLite store
def test_sqlite_data_survives_a_restart(tmp_path):
    path = tmp_path / "h.db"
    db = SqliteDatabase(path)
    ensure_indexes(db)
    seed_all(db, today=TODAY)
    db.patients.update_one({"hospital_id": "H001", "mrn": "MRN-1001"}, {"$set": {"phone": "+919999999999"}})
    again = SqliteDatabase(path)   # a new process opening the same file
    p = again.patients.find_one({"hospital_id": "H001", "mrn": "MRN-1001"})
    assert p["phone"] == "+919999999999" and isinstance(p["created_at"], datetime)


def _book(path, mrn, q):
    import os
    os.environ.setdefault("AUTH_MODE", "dev")
    from hospital_mcp.db import ensure_indexes as ei
    from hospital_mcp.errors import HospitalError
    from hospital_mcp.identity import resolve_identity
    from hospital_mcp.config import get_settings
    from hospital_mcp.services.context import Ctx
    from hospital_mcp.sqlitedb import SqliteDatabase as S
    from hospital_mcp.tools import REGISTRY, use_ctx
    db = S(path)
    ei(db)
    s = get_settings()
    ident = resolve_identity(db, {"sub": "dev|x", s.email_claim: RECEPTION}, s)
    c = Ctx(db, ident, clock=lambda: datetime(2026, 11, 16, 9, 0))
    args = dict(mrn=mrn, doctor_id="DOC-CARD-001", slot_start="2026-11-17T15:00:00")
    try:
        with use_ctx(c):
            cid = REGISTRY["book_appointment"].call(**args)["confirmation_id"]
            REGISTRY["book_appointment"].call(**args, confirmation_id=cid)
        q.put("ok")
    except HospitalError as e:
        q.put(e.code)


def test_two_processes_cannot_double_book(tmp_path):
    path = tmp_path / "race.db"
    db = SqliteDatabase(path)
    ensure_indexes(db)
    seed_all(db, today=TODAY)
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=_book, args=(str(path), m, q)) for m in ("MRN-1003", "MRN-1007", "MRN-1009")]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    results = [q.get(timeout=5) for _ in procs]
    assert results.count("ok") == 1, results
    assert SqliteDatabase(path).appointments.count_documents(
        {"hospital_id": "H001", "doctor_id": "DOC-CARD-001", "slot_start": datetime(2026, 11, 17, 15), "status": "booked"}) == 1
