"""Registration approval, admitting registered patients, doctor <-> patient messages,
logout and caching. Runs offline. All people here are made up."""

import re
import uuid
from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, text

from conftest import TEST_USERS
from server import auth, main, messages, notify

LAB = (Path(__file__).parent.parent / "sample_data" / "lab_reports" / "tb_naat_positive.txt").read_text()
STATIC = Path(main.STATIC_DIR)
DOB = "1988-03-09"
GOOD = {"full_name": "Kiran Test", "phone": "+91 98111 22233", "date_of_birth": DOB, "sex": "Female",
        "password": "Str0ng!pass", "confirm_password": "Str0ng!pass"}


def _fresh():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")


@pytest.fixture
def outbox(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []

    async def fake_send(to, subject, text_, page):
        sent.append({"to": to, "subject": subject, "text": text_, "html": page})
        return True, "sent"
    monkeypatch.setattr(notify, "send_email", fake_send)
    return sent


class Person:
    """A self-registered patient with their own logged-in client."""

    def __init__(self, c, email, uid):
        self.c, self.email, self.id = c, email, uid


@pytest.fixture
async def person():
    """A freshly registered (so PENDING) patient."""
    email = f"kiran.{uuid.uuid4().hex[:10]}@example.com"
    c = _fresh()
    r = await c.post("/api/auth/register", json={**GOOD, "email": email})
    assert r.status_code == 200, r.text
    p = Person(c, email, (await auth.find_user(email)).id)
    yield p
    await c.aclose()


async def _clinic_account():
    return auth._account(await auth.find_user(TEST_USERS["clinic"][0]))


async def _approve(client, p):
    """Approve in the database only, with no case: what the old Approve-only button left behind
    (existing data). The app itself only approves through Approve and admit."""
    await auth.set_patient_status(p.id, auth.APPROVED, await _clinic_account())


async def _approve_and_admit(client, p, **over):
    return await _admit(client, p, approve_registration=True, **over)


async def _admit(client, p, **over):
    body = {"name": "Kiran Test", "age": 37, "sex": "Female", "phone": "+919811122233", "email": "",
            "symptoms": "cough 3 weeks", "pathway": "tb", "patient_user_id": p.id, **over}
    return await client.clinic.post("/api/cases", json=body)


async def _linked_case(client, p) -> str:
    r = await _admit(client, p, confirm_duplicate=True)
    assert r.status_code == 200 and r.json()["linked"] is True, r.text
    return r.json()["session_id"]


async def _walk_in(client) -> str:
    r = await client.clinic.post("/api/cases", json={"name": "Walk In", "age": 40, "sex": "Male",
                                                      "symptoms": "cough", "pathway": "tb"})
    return r.json()["session_id"]


# ------------------------------------------------------------------ 1) registration needs clinic approval


async def test_new_registration_is_pending_and_sees_only_the_waiting_page(client, person):
    assert (await auth.find_user(person.email)).status == "pending"
    me = (await person.c.get("/api/auth/me")).json()
    assert me["status"] == "pending" and me["home"] == "/patient"
    page = await person.c.get("/patient")
    assert page.status_code == 200 and "Waiting for approval" in page.text
    assert "Your registration has been sent to the clinic. You'll get access once a staff member approves it." in page.text
    status = (await person.c.get("/api/patient/status")).json()
    assert status["status"] == "pending" and status["rejection_reason"] is None


async def test_pending_patient_gets_403_on_case_and_message_apis(client, person):
    # a case already linked to the account (e.g. a walk-in with the same email) stays hidden
    sid = (await client.clinic.post("/api/cases", json={"name": "Kiran Test", "age": 37, "sex": "Female",
                                                        "email": person.email, "symptoms": "cough", "pathway": "tb"})).json()["session_id"]
    token = (await main.cases.get(sid)).state["patient_token"]
    for method, path, kw in [("GET", "/api/patient/cases", {}), ("GET", f"/api/patient/{sid}", {}),
                             ("GET", f"/api/patient/{sid}?t={token}", {}),          # even with the email link
                             ("POST", f"/api/patient/{sid}/check-in", {"json": {"check_in": "fine"}}),
                             ("GET", f"/api/patient/{sid}/messages", {}),
                             ("POST", f"/api/patient/{sid}/messages", {"json": {"body": "hello"}})]:
        r = await person.c.request(method, path, **kw)
        assert r.status_code == 403, (method, path, r.status_code)
        assert "waiting for the clinic's approval" in r.json()["detail"]
    # the case page shell sends them back to the waiting page
    r = await person.c.get(f"/patient/{sid}")
    assert r.status_code == 303 and r.headers["location"] == "/patient"


async def test_approve_only_endpoint_is_gone(client, person):
    r = await client.clinic.post(f"/api/clinic/registrations/{person.id}/approve")
    assert r.status_code in (404, 405)
    assert (await auth.find_user(person.email)).status == "pending"
    page = (await client.clinic.get("/clinic")).text
    assert "Approve and admit" in page and 'el("button", "btn", "Approve")' not in page
    assert "/approve`" not in page and "registrations/${p.id}/approve" not in page


async def test_approve_and_admit_approves_with_the_case_and_is_audited(client, person, outbox):
    r = await _approve_and_admit(client, person)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["approved"] is True and out["linked"] is True
    sid = out["session_id"]
    assert (await main.cases.get(sid)).state["patient_account_id"] == person.id
    u = await auth.find_user(person.email)
    assert u.status == "approved" and u.approved_by == TEST_USERS["clinic"][2]
    audit = await auth.account_audit(person.id)
    assert audit[-1] == {**audit[-1], "action": "approved", "by": TEST_USERS["clinic"][2]}
    assert [c["session_id"] for c in (await person.c.get("/api/patient/cases")).json()] == [sid]
    page = await person.c.get("/patient")
    assert "Waiting for approval" not in page.text and "My cases" in page.text
    assert outbox[0]["to"] == person.email and "approved" in outbox[0]["subject"]
    # no longer a request; can't be approved twice
    reqs = (await client.clinic.get("/api/clinic/registrations")).json()
    assert person.id not in [x["id"] for x in reqs["requests"] + reqs["approved_waiting"]]
    again = await _approve_and_admit(client, person, confirm_duplicate=True)
    assert again.status_code == 200 and "approved" not in again.json()   # already approved: a plain admit


async def test_leaving_the_admission_form_keeps_the_patient_pending(client, person):
    """Opening the pre-filled form only reads the account; nothing is approved until it is submitted."""
    pre = await client.clinic.get(f"/api/clinic/patients/{person.id}")
    assert pre.status_code == 200 and pre.json()["status"] == "pending"
    assert (await auth.find_user(person.email)).status == "pending"
    reqs = (await client.clinic.get("/api/clinic/registrations")).json()
    assert person.id in [x["id"] for x in reqs["requests"]]
    # an admission without the approve flag (e.g. from an old page) doesn't approve either
    assert (await _admit(client, person)).status_code == 409
    assert (await auth.find_user(person.email)).status == "pending"
    # a failed admission (bad form) doesn't approve
    assert (await _approve_and_admit(client, person, pathway="nope")).status_code == 422
    assert (await auth.find_user(person.email)).status == "pending"


async def test_approve_and_admit_after_a_reject_opens_no_case(client, person, monkeypatch):
    """Someone rejects the registration while the form is open: no case, no approval."""
    before = {s.id for s in await main._all_cases()}
    real = auth.set_patient_status

    async def rejected_meanwhile(user_id, status, actor, reason=""):
        await real(user_id, auth.REJECTED, actor, "duplicate registration")
        return await real(user_id, status, actor, reason)          # now raises: no longer pending
    monkeypatch.setattr(auth, "set_patient_status", rejected_meanwhile)
    r = await _approve_and_admit(client, person)
    assert r.status_code == 409 and "not admitted" in r.json()["detail"]
    assert {s.id for s in await main._all_cases()} == before
    assert (await auth.find_user(person.email)).status == "rejected"


async def test_approved_accounts_without_a_case_are_listed_to_admit(client, person):
    await _approve(client, person)                       # old data: approved, no case
    reqs = (await client.clinic.get("/api/clinic/registrations")).json()
    assert person.id not in [x["id"] for x in reqs["requests"]]
    assert person.id in [x["id"] for x in reqs["approved_waiting"]]
    assert (await _admit(client, person)).status_code == 200
    reqs = (await client.clinic.get("/api/clinic/registrations")).json()
    assert person.id not in [x["id"] for x in reqs["approved_waiting"]]


async def test_rejection_needs_a_reason_shows_it_and_blocks_access(client, person, outbox):
    r = await client.clinic.post(f"/api/clinic/registrations/{person.id}/reject", json={"reason": "  "})
    assert r.status_code == 422
    reason = "We couldn't confirm your details. Bring an ID card."
    r = await client.clinic.post(f"/api/clinic/registrations/{person.id}/reject", json={"reason": reason})
    assert r.status_code == 200 and r.json()["audit"][-1]["detail"] == reason
    status = (await person.c.get("/api/patient/status")).json()
    assert status == {**status, "status": "rejected", "rejection_reason": reason}
    r = await person.c.get("/api/patient/cases")
    assert r.status_code == 403 and "contact the clinic desk" in r.json()["detail"]
    page = (await person.c.get("/patient")).text
    assert "Please contact the clinic desk." in page and "Registration not approved" in page
    assert reason in outbox[0]["text"] and outbox[0]["to"] == person.email
    # a rejected patient can't be admitted
    assert (await _admit(client, person)).status_code == 409


async def test_registration_requests_list_has_the_details_staff_need(client, person):
    r = (await client.clinic.get("/api/clinic/registrations")).json()
    row = next(x for x in r["requests"] if x["id"] == person.id)
    assert r["count"] >= 1
    assert row["full_name"] == "Kiran Test" and row["email"] == person.email and row["phone"] == "+919811122233"
    assert row["date_of_birth"] == DOB and row["age"] == auth.age_on(date.fromisoformat(DOB)) and row["sex"] == "Female"
    assert row["registered_at"] and "password_hash" not in row


async def test_email_is_skipped_quietly_when_not_set_up(client, person, monkeypatch):
    async def boom(*_):
        raise AssertionError("must not send without a key")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.setattr(notify, "send_email", boom)
    r = await _approve_and_admit(client, person)
    assert r.status_code == 200 and r.json()["approval_emailed"] is False


@pytest.mark.parametrize("role", ["doctor", "lab", "patient"])
async def test_only_clinic_staff_can_approve_reject_or_admit(client, person, role):
    c = client.role(role)
    r = await c.post("/api/cases", json={"name": "K", "age": 30, "sex": "Female", "symptoms": "cough",
                                         "pathway": "tb", "patient_user_id": person.id, "approve_registration": True})
    assert r.status_code == 403
    assert (await auth.find_user(person.email)).status == "pending"
    assert (await c.post(f"/api/clinic/registrations/{person.id}/reject", json={"reason": "no reason"})).status_code == 403
    assert (await c.get("/api/clinic/registrations")).status_code == 403
    assert (await c.get(f"/api/clinic/patients/{person.id}")).status_code == 403
    await _approve(client, person)
    r = await c.post("/api/cases", json={"name": "K", "age": 30, "sex": "Female", "symptoms": "cough",
                                         "pathway": "tb", "patient_user_id": person.id})
    assert r.status_code == 403
    assert (await auth.find_user(person.email)).status == "approved"


def test_migration_adds_status_columns_and_approves_existing_accounts(tmp_path):
    """An old data/sessions.db has a users table without the new columns."""
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR(254), password_hash VARCHAR(255), "
                          "full_name VARCHAR(100), role VARCHAR(20), phone VARCHAR(20), date_of_birth DATE, sex VARCHAR(10), "
                          "created_at DATETIME, failed_attempts INTEGER, locked_until DATETIME)"))
        conn.execute(text("INSERT INTO users (email, password_hash, full_name, role, created_at, failed_attempts) "
                          "VALUES ('old@example.com', 'x', 'Old Patient', 'patient', '2026-01-01', 0)"))
    with engine.begin() as conn:
        assert set(auth._migrate(conn)) == {"status", "approved_by", "approved_at", "rejection_reason"}
    with engine.begin() as conn:
        assert auth._migrate(conn) == []                                     # running again changes nothing
        assert conn.execute(text("SELECT status FROM users")).scalar_one() == "approved"
    engine.dispose()


async def test_staff_accounts_are_always_approved():
    acc = await auth.create_user(f"staff.{uuid.uuid4().hex[:8]}@carepathway.test", "Staff@1234!", "Staff X",
                                 auth.LAB, status=auth.PENDING)
    assert acc.status == "approved"


# ------------------------------------------------------------------ 2) clinic staff admit registered patients


async def _patients(client, **params):
    return (await client.clinic.get("/api/clinic/patients", params=params)).json()


async def test_patients_list_shows_only_admitted_and_is_searchable(client, person):
    assert person.id not in [p["id"] for p in await _patients(client)]
    await _approve(client, person)                       # approved but not admitted: still not listed
    assert person.id not in [p["id"] for p in await _patients(client)]
    sid = (await _admit(client, person)).json()["session_id"]
    for q in ("kiran", person.email.split("@")[0], "98111"):
        rows = [p for p in await _patients(client, q=q) if p["id"] == person.id]
        assert len(rows) == 1, q
    row = rows[0]
    assert row["kind"] == "registered" and row["case_count"] == 1 and row["date_of_birth"] == DOB
    assert row["latest_case"] == {**row["latest_case"], "session_id": sid, "current_step": "TESTS_ORDERED",
                                  "pathway_short": "TB"}
    assert person.id not in [p["id"] for p in await _patients(client, q="zzzz")]


async def test_patients_list_shows_the_latest_case_and_case_count(client, person):
    first = (await _approve_and_admit(client, person)).json()["session_id"]
    second = (await _admit(client, person, confirm_duplicate=True)).json()["session_id"]
    row = next(p for p in await _patients(client) if p["id"] == person.id)
    assert row["case_count"] == 2 and row["latest_case"]["session_id"] == second != first
    assert {c["session_id"] for c in row["open_cases"]} == {first, second}


async def test_walk_ins_are_listed_once_per_case(client):
    name = f"Walk In {uuid.uuid4().hex[:6]}"
    sids = []
    for _ in range(2):
        r = await client.clinic.post("/api/cases", json={"name": name, "age": 40, "sex": "Male", "phone": "+91 90000 12345",
                                                          "symptoms": "cough", "pathway": "tb"})
        sids.append(r.json()["session_id"])
    # (the scripted test model registers every case as "Test Patient"; real cases use the desk's details)
    rows = [p for p in await _patients(client, q="90000") if p["latest_case"]["session_id"] in sids]
    assert sorted(r["latest_case"]["session_id"] for r in rows) == sorted(sids)
    assert all(r["kind"] == "walk_in" for r in rows)
    assert all(r["id"] is None and r["case_count"] == 1 and r["latest_case"]["current_step"] for r in rows)


async def test_patients_page_has_no_admit_button_and_names_open_the_case(client):
    page = (await client.clinic.get("/clinic")).text
    body = page[page.index("async function renderPatients"):page.index("/* ---------------- refresh loop")]
    assert '"Admit"' not in body and "#admit-" not in body
    assert 'a.href = "#" + c.session_id' in body and "const c = p.latest_case" in body
    assert '"Status"' in body


async def test_admit_prefills_from_the_account_and_links_the_case(client, person):
    await _approve(client, person)
    pre = (await client.clinic.get(f"/api/clinic/patients/{person.id}")).json()
    assert pre == {**pre, "full_name": "Kiran Test", "email": person.email, "phone": "+919811122233", "sex": "Female",
                   "age": auth.age_on(date.fromisoformat(DOB)), "open_cases": []}
    r = await _admit(client, person)                     # no email typed: the account's email is used
    assert r.status_code == 200 and r.json()["linked"] is True
    sid = r.json()["session_id"]
    st = (await main.cases.get(sid)).state
    assert st["patient_account_id"] == person.id and st["contact"]["email"] == person.email
    assert [c["session_id"] for c in (await person.c.get("/api/patient/cases")).json()] == [sid]


async def test_admitting_a_patient_with_an_open_case_needs_confirmation(client, person):
    await _approve(client, person)
    first = (await _admit(client, person)).json()["session_id"]
    r = await _admit(client, person)
    assert r.status_code == 409 and r.json()["duplicate"] is True
    assert [c["session_id"] for c in r.json()["open_cases"]] == [first]
    assert [c["session_id"] for c in (await client.clinic.get(f"/api/clinic/patients/{person.id}")).json()["open_cases"]] == [first]
    r = await _admit(client, person, confirm_duplicate=True)
    assert r.status_code == 200 and r.json()["session_id"] != first


async def test_pending_patient_cannot_be_admitted_and_walk_in_still_works(client, person):
    r = await _admit(client, person)
    assert r.status_code == 409 and "Approve and admit" in r.json()["detail"]
    sid = await _walk_in(client)
    assert (await client.clinic.get(f"/api/cases/{sid}")).status_code == 200


# ------------------------------------------------------------------ 3) doctor <-> patient messages


async def test_messages_both_ways_with_unread_counts_and_no_ai(client, person, outbox):
    await _approve(client, person)
    sid = await _linked_case(client, person)
    events_before = len((await main.cases.get(sid)).events)

    r = await person.c.post(f"/api/patient/{sid}/messages", json={"body": "  Can I take the tablets after food?  "})
    assert r.status_code == 200 and r.json()["body"] == "Can I take the tablets after food?"
    row = lambda ov: next(c for c in ov["cases"] if c["session_id"] == sid)  # noqa: E731
    ov = (await client.doctor.get("/api/doctor/messages")).json()
    assert row(ov)["unread"] == 1 and ov["total_unread"] >= 1 and ov["cases"][0]["last_ts"] >= row(ov)["last_ts"]

    thread = (await client.doctor.get(f"/api/doctor/messages/{sid}")).json()     # opening it marks it read
    mine = [m for m in thread["messages"] if m["source"] == "message"]
    assert mine[-1] == {**mine[-1], "from_role": "patient", "from": "Kiran Test"}
    assert row((await client.doctor.get("/api/doctor/messages")).json())["unread"] == 0

    outbox.clear()
    r = await client.doctor.post(f"/api/doctor/messages/{sid}", json={"body": "Yes, after food is fine."})
    assert r.status_code == 200 and r.json()["from"] == TEST_USERS["doctor"][2]
    # the patient is told there's a message, never what it says
    assert len(outbox) == 1 and outbox[0]["to"] == person.email
    assert "after food" not in outbox[0]["text"] and "after food" not in outbox[0]["html"]
    assert f"/patient/{sid}" in outbox[0]["text"]

    cases = (await person.c.get("/api/patient/cases")).json()
    assert cases[0]["unread"] == 1
    t = (await person.c.get(f"/api/patient/{sid}/messages")).json()
    bodies = [(m["from_role"], m["from"], m["body"]) for m in t["messages"]]
    assert ("doctor", TEST_USERS["doctor"][2], "Yes, after food is fine.") in bodies
    assert any(m["from_role"] == "care_team" and m["from"] == "Care team" for m in t["messages"])   # inbox messages
    ts = [m["ts"] for m in t["messages"]]
    assert ts == sorted(ts, key=main._parse_ts)                                       # time order
    assert (await person.c.get("/api/patient/cases")).json()[0]["unread"] == 0
    # no AI ran: the case's agent session is untouched
    assert len((await main.cases.get(sid)).events) == events_before


async def test_any_doctor_can_reply_and_each_reply_shows_its_doctor(client, person):
    await _approve(client, person)
    sid = await _linked_case(client, person)
    other = await auth.create_user(f"dr.{uuid.uuid4().hex[:8]}@carepathway.test", "Doctor@5555!", "Dr. Second Test", auth.DOCTOR)
    async with _fresh() as c2:
        r = await c2.post("/api/auth/login", json={"email": other.email, "password": "Doctor@5555!"})
        assert r.status_code == 200
        assert (await c2.post(f"/api/doctor/messages/{sid}", json={"body": "From the second doctor"})).status_code == 200
    assert (await client.doctor.post(f"/api/doctor/messages/{sid}", json={"body": "From the first"})).status_code == 200
    froms = [m["from"] for m in (await person.c.get(f"/api/patient/{sid}/messages")).json()["messages"] if m["source"] == "message"]
    assert froms == ["Dr. Second Test", TEST_USERS["doctor"][2]]


async def test_patient_cannot_read_or_post_on_another_patients_case(client, person):
    await _approve(client, person)
    sid = await _linked_case(client, person)
    # client.patient is a different (approved) patient
    assert (await client.patient.get(f"/api/patient/{sid}/messages")).status_code == 404
    assert (await client.patient.post(f"/api/patient/{sid}/messages", json={"body": "hi"})).status_code == 404
    # an unlinked walk-in case is not theirs either
    walk = await _walk_in(client)
    assert (await person.c.get(f"/api/patient/{walk}/messages")).status_code == 404


async def test_clinic_and_lab_staff_get_403_on_messaging(client, person):
    await _approve(client, person)
    sid = await _linked_case(client, person)
    for role in ("clinic", "lab"):
        c = client.role(role)
        for method, path, kw in [("GET", "/api/doctor/messages", {}), ("GET", f"/api/doctor/messages/{sid}", {}),
                                 ("POST", f"/api/doctor/messages/{sid}", {"json": {"body": "x"}}),
                                 ("GET", f"/api/patient/{sid}/messages", {}),
                                 ("POST", f"/api/patient/{sid}/messages", {"json": {"body": "x"}})]:
            assert (await c.request(method, path, **kw)).status_code == 403, (role, path)
    # a patient can't post as a doctor
    assert (await person.c.post(f"/api/doctor/messages/{sid}", json={"body": "x"})).status_code == 403


async def test_message_length_and_daily_limit(client, person):
    await _approve(client, person)
    sid = await _linked_case(client, person)
    url = f"/api/patient/{sid}/messages"
    assert (await person.c.post(url, json={"body": "x" * 2001})).status_code == 422
    assert (await person.c.post(url, json={"body": "   "})).status_code == 422
    assert (await person.c.post(url, json={"body": "x" * 2000})).status_code == 200
    for i in range(messages.PATIENT_DAILY_LIMIT - 1):
        assert (await person.c.post(url, json={"body": f"message {i}"})).status_code == 200
    r = await person.c.post(url, json={"body": "one too many"})
    assert r.status_code == 429 and "30 messages a day" in r.json()["detail"]
    # doctors have no daily limit
    assert (await client.doctor.post(f"/api/doctor/messages/{sid}", json={"body": "ok"})).status_code == 200


async def test_check_in_reply_is_in_the_thread_and_thread_is_read_only_after_completed(client, person):
    await _approve(client, person)
    sid = await _linked_case(client, person)
    await client.lab.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    await client.doctor.post("/webhooks/doctor_decision", json={"session_id": sid, "decision": "approve", "notes": "Start."})
    r = await person.c.post(f"/api/patient/{sid}/check-in", json={"check_in": "I have finished the course."})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert (await person.c.post(f"/api/patient/{sid}/messages", json={"body": "Before closing"})).status_code == 200
    r = await client.doctor.post("/webhooks/doctor_follow_up", json={"session_id": sid, "outcome": "completed",
                                                                      "reply": "Well done, course complete."})
    assert r.status_code == 200, r.text
    t = (await person.c.get(f"/api/patient/{sid}/messages")).json()
    replies = [m for m in t["messages"] if m["body"] == "Well done, course complete."]
    assert len(replies) == 1 and replies[0]["from_role"] == "doctor" and replies[0]["from"] == TEST_USERS["doctor"][2]
    assert replies[0]["kind"] == "check_in_reply"
    assert t["read_only"] is True and "read-only" in t["read_only_reason"]
    assert (await person.c.post(f"/api/patient/{sid}/messages", json={"body": "after"})).status_code == 409
    assert (await client.doctor.post(f"/api/doctor/messages/{sid}", json={"body": "after"})).status_code == 409
    assert (await client.doctor.get(f"/api/doctor/messages/{sid}")).json()["read_only"] is True


async def test_script_in_a_message_comes_back_as_plain_text(client, person):
    await _approve(client, person)
    sid = await _linked_case(client, person)
    evil = '<script>alert("x")</script><img src=x onerror=alert(1)>'
    assert (await person.c.post(f"/api/patient/{sid}/messages", json={"body": evil})).status_code == 200
    for c, url in ((person.c, f"/api/patient/{sid}/messages"), (client.doctor, f"/api/doctor/messages/{sid}")):
        r = await c.get(url)
        assert r.headers["content-type"].startswith("application/json")      # data, never an HTML page
        assert evil in [m["body"] for m in r.json()["messages"]]               # stored and returned as typed
    # and the pages only ever put message text on screen with textContent
    js = (STATIC / "assets" / "thread.js").read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "DOMParser", "createContextualFragment"):
        assert unsafe not in code, unsafe
    assert "textContent" in code
    for page in ("patient.html", "doctor.html"):
        html = (STATIC / page).read_text(encoding="utf-8")
        assert "/assets/thread.js" in html and "CareThread.render(" in html


async def test_doctor_cannot_message_an_unlinked_case(client):
    sid = await _walk_in(client)
    r = await client.doctor.post(f"/api/doctor/messages/{sid}", json={"body": "hello"})
    assert r.status_code == 409 and "isn't linked" in r.json()["detail"]


# ------------------------------------------------------------------ 4) logout and caching


async def test_logout_clears_the_session_and_cookie(client, person):
    await _approve(client, person)
    assert (await person.c.get("/api/patient/cases")).status_code == 200
    token = person.c.cookies.get(auth.COOKIE)
    r = await person.c.post("/api/auth/logout")
    assert r.status_code == 200 and r.json()["redirect"] == "/"
    assert auth.COOKIE in r.headers["set-cookie"] and "max-age=0" in r.headers["set-cookie"].lower()
    assert r.headers["cache-control"] == "no-store"
    async with _fresh() as c:
        c.cookies.set(auth.COOKIE, token)                                   # replaying the old cookie
        assert (await c.get("/api/patient/cases")).status_code == 401
        r = await c.get("/patient")
        assert r.status_code == 303 and r.headers["location"] == "/"


@pytest.mark.parametrize("role, path", [
    ("clinic", "/clinic"), ("doctor", "/doctor"), ("lab", "/lab"), ("patient", "/patient"),
    ("clinic", "/api/cases"), ("clinic", "/api/clinic/registrations"), ("doctor", "/api/doctor/messages"),
    ("doctor", "/api/doctor/queue"), ("patient", "/api/patient/cases"), ("patient", "/api/auth/me"),
])
async def test_authenticated_responses_are_not_cached(client, role, path):
    r = await client.role(role).get(path)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", path


async def test_pending_page_and_case_page_responses_are_not_cached(client, person):
    for path in ("/patient", "/api/patient/status"):
        assert (await person.c.get(path)).headers["cache-control"] == "no-store"


def _css_colour(value, tokens):
    """A #RRGGBB colour, following var(--name) through the :root variables in tokens.css."""
    value = value.strip()
    while value.startswith("var("):
        name = value[4:-1].strip()
        value = re.search(re.escape(name) + r":\s*([^;]+);", tokens).group(1).strip()
    assert re.fullmatch(r"#[0-9A-Fa-f]{6}", value), value
    return value


def _contrast(a, b):
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


async def test_every_logged_in_page_uses_the_shared_logout_button(client):
    css = (STATIC / "assets" / "care.css").read_text(encoding="utf-8")
    rule = re.search(r"\.logout-btn \{([^}]*)\}", css).group(1)
    for part in ("padding: 8px 16px", "border-radius: 4px", "border: 2px solid", "700 17px"):
        assert part in rule, part
    assert ".logout-btn:hover" in css and ".logout-btn:focus-visible" in css
    # The button sits on the blue header bar: its text and its outline must both stand out from it.
    tokens = (STATIC / "assets" / "tokens.css").read_text(encoding="utf-8")
    header_bg = _css_colour(re.search(r"\.topbar-bar \{[^}]*background: ([^;]+);", tokens).group(1), tokens)
    text = _css_colour(re.search(r"(?:^|;)\s*color: ([^;]+);", rule).group(1), tokens)
    border = _css_colour(re.search(r"border: 2px solid ([^;]+);", rule).group(1), tokens)
    assert _contrast(text, header_bg) >= 4.5, (text, header_bg)       # WCAG AA for text
    assert _contrast(border, header_bg) >= 3, (border, header_bg)     # WCAG AA for a control's edge
    js = (STATIC / "assets" / "account.js").read_text(encoding="utf-8")
    assert '"logout-btn"' in js and "Log out" in js
    for page in ("clinic.html", "doctor.html", "lab.html", "patient_home.html", "patient.html", "patient_pending.html"):
        html = (STATIC / page).read_text(encoding="utf-8")
        assert "/assets/account.js" in html and "/assets/care.css" in html, page
        assert "btn ghost small" not in html, page                     # the old low-contrast logout is gone
