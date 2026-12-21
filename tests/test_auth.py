"""Logins, registration, roles and server-side access control. Runs offline.

All accounts here are made up and live only in the throwaway test database.
"""

import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from conftest import TEST_USERS, WEBHOOK_TOKEN
from server import auth, main

LAB = (Path(__file__).parent.parent / "sample_data" / "lab_reports" / "tb_naat_positive.txt").read_text()
GOOD = {"full_name": "Asha Kumari", "phone": "+91 98765 43210", "date_of_birth": "1990-05-17",
        "sex": "Female", "password": "Str0ng!pass", "confirm_password": "Str0ng!pass"}


def _email(tag="p") -> str:
    return f"{tag}.{uuid.uuid4().hex[:10]}@example.com"


def _fresh():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")


async def _register(c, **over) -> httpx.Response:
    return await c.post("/api/auth/register", json={**GOOD, "email": _email(), **over})


async def _approve(client, email) -> None:
    """Self-registered patients start pending; clinic staff approve them (directly in the
    database here: the app approves only through Approve and admit)."""
    user = await auth.find_user(email)
    staff = auth._account(await auth.find_user(TEST_USERS["clinic"][0]))
    await auth.set_patient_status(user.id, auth.APPROVED, staff)


async def _new_case(client, email="") -> str:
    r = await client.clinic.post("/api/cases", json={
        "name": "Test Patient", "age": 40, "sex": "Male", "phone": "+91 90000 00000",
        "email": email, "symptoms": "cough 3 weeks", "pathway": "tb"})
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


# ------------------------------------------------------------------ a) login


@pytest.mark.parametrize("body, field", [
    ({"password": "x"}, "email"),
    ({"email": "   ", "password": "x"}, "email"),
    ({"email": "not-an-email", "password": "x"}, "email"),
    ({"email": "a@b", "password": "x"}, "email"),
    ({"email": "a" * 250 + "@x.com", "password": "x"}, "email"),
    ({"email": "someone@example.com"}, "password"),
    ({"email": "someone@example.com", "password": ""}, "password"),
    ({"email": "someone@example.com", "password": "x" * 129}, "password"),
])
async def test_login_validation_errors(body, field):
    async with _fresh() as c:
        r = await c.post("/api/auth/login", json=body)
    assert r.status_code == 422 and field in r.json()["errors"], r.text
    assert auth.COOKIE not in r.cookies


async def test_login_is_trimmed_and_case_insensitive(role_cookies):
    email, password, _, role = TEST_USERS["clinic"]
    async with _fresh() as c:
        r = await c.post("/api/auth/login", json={"email": f"  {email.upper()} ", "password": password})
        assert r.status_code == 200 and r.json()["redirect"] == "/clinic"
        assert (await c.get("/api/auth/me")).json()["role"] == role


async def test_wrong_password_and_unknown_email_get_the_same_generic_message(role_cookies):
    email, password, _, _ = TEST_USERS["doctor"]
    async with _fresh() as c:
        wrong = await c.post("/api/auth/login", json={"email": email, "password": password + "x"})
        nobody = await c.post("/api/auth/login", json={"email": _email("nobody"), "password": password})
    assert wrong.status_code == nobody.status_code == 401
    assert wrong.json() == nobody.json() == {"detail": "Email or password is incorrect."}


@pytest.mark.parametrize("registered", [True, False])
async def test_five_failures_lock_the_email_for_15_minutes(monkeypatch, registered):
    email, password = _email("lock"), "Str0ng!pass"
    async with _fresh() as c:
        if registered:
            assert (await _register(c, email=email, password=password, confirm_password=password)).status_code == 200
            await c.post("/api/auth/logout")
        for _ in range(5):
            r = await c.post("/api/auth/login", json={"email": email, "password": "Wrong!pass1"})
            assert r.status_code == 401
        locked = await c.post("/api/auth/login", json={"email": email, "password": password})
        assert locked.status_code == 429 and "15 minutes" in locked.json()["detail"]   # even the right password
        assert 895 <= locked.json()["retry_after_seconds"] <= 900
        assert locked.headers["retry-after"] == str(locked.json()["retry_after_seconds"])
        # the countdown runs down
        soon = auth._utcnow() + timedelta(minutes=10)
        monkeypatch.setattr(auth, "_utcnow", lambda: soon)
        still = await c.post("/api/auth/login", json={"email": email, "password": password})
        assert still.status_code == 429 and 295 <= still.json()["retry_after_seconds"] <= 300
        later = auth._utcnow() + timedelta(minutes=16)
        monkeypatch.setattr(auth, "_utcnow", lambda: later)
        after = await c.post("/api/auth/login", json={"email": email, "password": password})
        assert after.status_code == (200 if registered else 401)


async def test_login_cookie_is_httponly_lax_and_expires_in_8_hours(role_cookies):
    email, password, _, _ = TEST_USERS["lab"]
    async with _fresh() as c:
        r = await c.post("/api/auth/login", json={"email": email, "password": password})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=28800" in cookie
    assert "secure" not in cookie                                              # plain http in tests
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="https://test") as c:
        r = await c.post("/api/auth/login", json={"email": email, "password": password})
    assert "secure" in r.headers["set-cookie"].lower()                         # https: Secure


async def test_logout_ends_the_session_on_the_server(role_cookies):
    email, password, _, _ = TEST_USERS["clinic"]
    async with _fresh() as c:
        r = await c.post("/api/auth/login", json={"email": email, "password": password})
        token = r.cookies[auth.COOKIE]
        await c.post("/api/auth/logout")
    async with _fresh() as c:
        c.cookies.set(auth.COOKIE, token)                                      # replaying the old cookie
        assert (await c.get("/api/auth/me")).status_code == 401
        assert (await c.get("/api/cases")).status_code == 401


async def test_expired_session_is_rejected(monkeypatch, client):
    assert (await client.clinic.get("/api/auth/me")).status_code == 200
    later = auth._utcnow() + timedelta(hours=8, minutes=1)
    monkeypatch.setattr(auth, "_utcnow", lambda: later)
    async with _fresh() as c:
        email, password, _, _ = TEST_USERS["clinic"]
        token = (await c.post("/api/auth/login", json={"email": email, "password": password})).cookies[auth.COOKIE]
    monkeypatch.setattr(auth, "_utcnow", lambda: later + timedelta(hours=8, seconds=1))
    async with _fresh() as c:
        c.cookies.set(auth.COOKIE, token)
        assert (await c.get("/api/auth/me")).status_code == 401


# ------------------------------------------------------------------ b) registration


@pytest.mark.parametrize("over, field", [
    ({"full_name": ""}, "full_name"),
    ({"full_name": "A"}, "full_name"),
    ({"full_name": "x" * 101}, "full_name"),
    ({"full_name": "R2-D2"}, "full_name"),
    ({"full_name": "Asha <script>"}, "full_name"),
    ({"email": "nope"}, "email"),
    ({"phone": ""}, "phone"),
    ({"phone": "12345"}, "phone"),
    ({"phone": "5876543210"}, "phone"),                     # must start 6-9
    ({"phone": "+44 7911 123456"}, "phone"),
    ({"date_of_birth": ""}, "date_of_birth"),
    ({"date_of_birth": "2001-02-30"}, "date_of_birth"),     # not a real date
    ({"date_of_birth": "2999-01-01"}, "date_of_birth"),     # future
    ({"date_of_birth": "1880-01-01"}, "date_of_birth"),     # over 120
    ({"sex": "Unknown"}, "sex"),
    ({"password": "Sh0rt!", "confirm_password": "Sh0rt!"}, "password"),
    ({"password": "alllowercase1!", "confirm_password": "alllowercase1!"}, "password"),
    ({"password": "NoDigits!!", "confirm_password": "NoDigits!!"}, "password"),
    ({"password": "NoSymbol123", "confirm_password": "NoSymbol123"}, "password"),
    ({"password": "A1!" + "a" * 126, "confirm_password": "A1!" + "a" * 126}, "password"),   # 129 chars
    ({"confirm_password": "Different1!"}, "confirm_password"),
])
async def test_registration_validation(over, field):
    async with _fresh() as c:
        r = await _register(c, **over)
    assert r.status_code == 422 and field in r.json()["errors"], (over, r.text)


async def test_registration_accepts_good_details_and_normalises_them():
    email = _email("ok")
    async with _fresh() as c:
        r = await _register(c, email=f"  {email.upper()} ", full_name="Mary-Ann  O'Neil Jr.", phone="9876543210")
        assert r.status_code == 200 and r.json()["redirect"] == "/patient", r.text
        assert (await c.get("/api/auth/me")).json()["name"] == "Mary-Ann O'Neil Jr."
    user = await auth.find_user(email)
    assert user.email == email and user.phone == "+919876543210" and user.role == "patient"


async def test_duplicate_email_is_refused_case_insensitively():
    email = _email("dup")
    async with _fresh() as c:
        assert (await _register(c, email=email)).status_code == 200
    async with _fresh() as c:
        r = await _register(c, email=email.upper())
    assert r.status_code == 409 and "already registered" in r.json()["errors"]["email"]


@pytest.mark.parametrize("role", ["doctor", "clinic_staff", "lab_staff", "admin"])
async def test_role_in_register_request_is_ignored(role):
    email = _email("sneaky")
    async with _fresh() as c:
        r = await _register(c, email=email, role=role)
        assert r.status_code == 200
        assert (await c.get("/api/auth/me")).json()["role"] == "patient"
        assert (await c.get("/doctor")).status_code == 403
        assert (await c.get("/api/cases")).status_code == 403
    assert (await auth.find_user(email)).role == "patient"


# ------------------------------------------------------------------ c) every role only reaches its own routes

PAGES = {"/clinic": "clinic", "/doctor": "doctor", "/lab": "lab", "/patient": "patient"}

# (method, path, kwargs, roles allowed). {sid} is a real case.
APIS = [
    ("POST", "/api/cases", {"json": {"name": "X", "age": 30, "sex": "Male", "symptoms": "s", "pathway": "tb"}}, {"clinic"}),
    ("GET", "/api/cases", {}, {"clinic", "doctor", "lab"}),
    ("GET", "/api/cases/{sid}", {}, {"clinic", "doctor", "lab"}),
    ("GET", "/api/cases/{sid}/patient-link", {}, {"clinic"}),
    ("POST", "/api/cases/{sid}/chat", {"json": {"message": "status?"}}, {"clinic"}),
    ("POST", "/api/triage", {"json": {"symptoms": "cough"}}, {"clinic"}),
    ("GET", "/api/pathways", {}, {"clinic", "doctor", "lab"}),
    ("GET", "/api/samples", {}, {"lab"}),
    ("GET", "/api/samples/lab_reports/tb_naat_positive.txt", {}, {"lab"}),
    ("GET", "/api/cases/{sid}/xray", {}, {"clinic", "doctor"}),
    ("GET", "/api/cases/{sid}/lab_report", {}, {"clinic", "doctor"}),
    ("GET", "/api/doctor/queue", {}, {"doctor"}),
    ("GET", "/api/patient/cases", {}, {"patient"}),
    ("GET", "/api/dev-mode", {}, {"clinic", "doctor", "lab"}),
    ("POST", "/webhooks/results_ready", {"data": {"session_id": "{sid}", "lab_report_text": "x"}}, {"lab"}),
    ("POST", "/webhooks/doctor_decision", {"json": {"session_id": "{sid}", "decision": "approve"}}, {"doctor"}),
    ("POST", "/webhooks/doctor_follow_up", {"json": {"session_id": "{sid}", "outcome": "continue", "reply": "x"}}, {"doctor"}),
    ("POST", "/webhooks/follow_up_due", {"json": {"session_id": "{sid}", "check_in": "x"}}, set()),
    # registration approval and admitting registered patients
    ("GET", "/api/clinic/registrations", {}, {"clinic"}),
    ("POST", "/api/clinic/registrations/999999/reject", {"json": {"reason": "Not a patient here"}}, {"clinic"}),
    ("GET", "/api/clinic/patients", {}, {"clinic"}),
    ("GET", "/api/clinic/patients/999999", {}, {"clinic"}),
    ("GET", "/api/patient/status", {}, {"patient"}),
    # doctor <-> patient messages
    ("GET", "/api/patient/{sid}/messages", {}, {"patient"}),
    ("POST", "/api/patient/{sid}/messages", {"json": {"body": "hello"}}, {"patient"}),
    ("GET", "/api/doctor/messages", {}, {"doctor"}),
    ("GET", "/api/doctor/messages/{sid}", {}, {"doctor"}),
    ("POST", "/api/doctor/messages/{sid}", {"json": {"body": "hello"}}, {"doctor"}),
]


def _fill(obj, sid):
    if isinstance(obj, str):
        return obj.replace("{sid}", sid)
    if isinstance(obj, dict):
        return {k: _fill(v, sid) for k, v in obj.items()}
    return obj


@pytest.fixture
async def sid(client):
    return await _new_case(client)


@pytest.mark.parametrize("page, owner", PAGES.items())
@pytest.mark.parametrize("role", ["clinic", "doctor", "lab", "patient"])
async def test_pages_are_403_for_other_roles(client, page, owner, role):
    r = await client.role(role).get(page)
    assert r.status_code == (200 if role == owner else 403), (role, page)


@pytest.mark.parametrize("method, path, kwargs, allowed", APIS, ids=[f"{m} {p}" for m, p, _, _ in APIS])
async def test_apis_are_403_for_other_roles(client, sid, method, path, kwargs, allowed):
    for role in ("clinic", "doctor", "lab", "patient"):
        r = await client.role(role).request(method, _fill(path, sid), **_fill(kwargs, sid))
        if role in allowed:
            assert r.status_code not in (401, 403), (role, method, path, r.status_code)
        else:
            assert r.status_code == 403, (role, method, path, r.status_code)


async def test_roles_are_strict_when_dev_mode_is_off(client, sid):
    assert auth.DEV_MODE is False
    assert (await client.clinic.post("/webhooks/doctor_decision", json={"session_id": sid, "decision": "approve"})).status_code == 403
    assert (await client.lab.get("/api/doctor/queue")).status_code == 403
    assert (await client.doctor.post("/api/cases", json={"name": "X", "age": 3, "sex": "Male", "symptoms": "s"})).status_code == 403
    assert (await client.clinic.get("/api/samples")).status_code == 403
    assert (await client.doctor.post("/webhooks/follow_up_due", json={"session_id": sid, "check_in": "x"})).status_code == 403


async def test_webhooks_accept_the_machine_token(client, sid):
    r = await client.machine.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    assert r.status_code == 200 and r.json()["error"] is None
    r = await client.machine.post("/webhooks/doctor_decision", json={
        "session_id": sid, "decision": "approve", "notes": "Start.", "doctor_name": "Dr. Lab System"})
    assert r.status_code == 200
    st = (await main.cases.get(sid)).state
    assert st["doctor_decision"]["doctor"] == "Dr. Lab System"         # machine calls may name the doctor
    async with _fresh() as c:
        bad = await c.post("/webhooks/doctor_decision", headers={"X-Webhook-Token": "wrong"},
                           json={"session_id": sid, "decision": "approve"})
        assert bad.status_code == 401
    assert (await client.machine.get("/api/cases")).status_code == 401   # the token only opens webhooks


async def test_lab_sees_a_reduced_case_without_findings_or_decisions(client):
    sid = await _new_case(client, email="lab.view@example.com")
    await client.lab.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    await client.doctor.post("/webhooks/doctor_decision", json={"session_id": sid, "decision": "approve", "notes": "Start."})
    st = (await client.lab.get(f"/api/cases/{sid}")).json()["state"]
    assert set(st) == {"patient", "pathway_id", "current_step", "pending_signals", "tests_ordered", "audit_log"}
    assert set(st["patient"]) <= {"name", "age", "sex"}
    body = (await client.lab.get(f"/api/cases/{sid}")).text
    assert "MTB" not in body and "Start." not in body and "positive" not in body
    row = next(r for r in (await client.lab.get("/api/cases")).json() if r["session_id"] == sid)
    assert row["lab_flag"] == "" and row["imaging_level"] == "" and row["recent"] == []


async def test_acting_user_is_in_the_audit_log_and_doctor_name_comes_from_the_login(client, sid):
    await client.clinic.post(f"/api/cases/{sid}/chat", json={"message": "status?"})
    await client.lab.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    await client.doctor.post("/webhooks/doctor_decision", json={
        "session_id": sid, "decision": "approve", "notes": "Start.", "doctor_name": "Someone Else"})
    st = (await client.clinic.get(f"/api/cases/{sid}")).json()["state"]
    events = " | ".join(a["event"] for a in st["audit_log"])
    assert "Case opened by Test Clinic (clinic_staff)" in events
    assert "Test Clinic (clinic_staff) messaged the coordinator" in events
    assert "from Test Lab (lab_staff)" in events and "from Dr. Test Doctor (doctor)" in events
    assert st["doctor_decision"]["doctor"] == "Dr. Test Doctor"


# ------------------------------------------------------------------ d) patients only see their own cases


async def test_patient_sees_only_linked_cases(client):
    email = _email("linked")
    async with _fresh() as asha:
        assert (await _register(asha, email=email)).status_code == 200
        await _approve(client, email)
        r = await client.clinic.post("/api/cases", json={
            "name": "Asha Kumari", "age": 35, "sex": "Female", "email": email.upper(),
            "symptoms": "cough 3 weeks", "pathway": "tb"})
        assert r.status_code == 200 and r.json()["linked"] is True
        sid = r.json()["session_id"]
        other = await _new_case(client, email="someone.else@example.com")
        # her dashboard lists her case only, and she can open it without the email link
        mine = (await asha.get("/api/patient/cases")).json()
        assert [c["session_id"] for c in mine] == [sid]
        assert (await asha.get(f"/api/patient/{sid}")).status_code == 200
        # someone else's case: not found (never confirms it exists), no check-in either
        assert (await asha.get(f"/api/patient/{other}")).status_code == 404
        assert (await asha.post(f"/api/patient/{other}/check-in", json={"check_in": "Fine"})).status_code == 404
        # and no staff data at all
        assert (await asha.get(f"/api/cases/{sid}")).status_code == 403
    # another logged-in patient can't open Asha's case
    assert (await client.patient.get(f"/api/patient/{sid}")).status_code == 404
    assert sid not in [c["session_id"] for c in (await client.patient.get("/api/patient/cases")).json()]
    # staff see that it is linked, but never the account id
    st = (await client.clinic.get(f"/api/cases/{sid}")).json()["state"]
    assert st["linked_account"] is True and "patient_account_id" not in st


async def test_staff_emails_are_never_linked_as_patients(client):
    r = await client.clinic.post("/api/cases", json={
        "name": "Staff Member", "age": 30, "sex": "Male", "email": TEST_USERS["doctor"][0],
        "symptoms": "cough", "pathway": "tb"})
    assert r.json()["linked"] is False


async def test_patient_without_a_link_sees_the_waiting_message(client):
    async with _fresh() as c:
        email = _email("nolink")
        await _register(c, email=email)
        await _approve(client, email)
        assert (await c.get("/api/patient/cases")).json() == []
        assert "Your care team will link your case at the clinic desk." in (await c.get("/patient")).text \
            or "Your care team will link your case at the clinic desk." in Path(main.STATIC_DIR / "patient_home.html").read_text(encoding="utf-8")


# ------------------------------------------------------------------ e) not logged in


@pytest.mark.parametrize("page", ["/clinic", "/doctor", "/lab", "/patient"])
async def test_pages_redirect_to_login_when_logged_out(client, page):
    r = await client.anon.get(page)
    assert r.status_code == 303 and r.headers["location"] == "/"


@pytest.mark.parametrize("method, path, kwargs, allowed", APIS, ids=[f"{m} {p}" for m, p, _, _ in APIS])
async def test_apis_are_401_when_logged_out(client, sid, method, path, kwargs, allowed):
    r = await client.anon.request(method, _fill(path, sid), **_fill(kwargs, sid))
    assert r.status_code == 401, (method, path, r.status_code)


async def test_logged_in_user_is_sent_from_login_page_to_their_screen(client):
    for role, home in (("clinic", "/clinic"), ("doctor", "/doctor"), ("lab", "/lab"), ("patient", "/patient")):
        r = await client.role(role).get("/")
        assert r.status_code == 303 and r.headers["location"] == home


def _dependency_roles(dependant) -> list:
    found = []
    for dep in dependant.dependencies:
        if hasattr(dep.call, "roles"):
            found.append(dep.call.roles)
        found += _dependency_roles(dep)
    return found


def test_every_route_is_protected_or_deliberately_public():
    """Fails if someone adds a route without deciding who may use it."""
    from fastapi.routing import APIRoute
    from starlette.routing import Mount
    deliberately_public = auth.PUBLIC_ROUTES | {
        ("/patient/{session_id}", "GET"),               # page shell; its API checks login or private link
        ("/api/patient/{session_id}", "GET"),           # login (linked patient) or private link, checked inside
        ("/api/patient/{session_id}/check-in", "POST"),
    }
    gated = {id(r) for r in main.ADK_ROUTES}
    unprotected = []

    def flatten(routes):          # newer FastAPI wraps an included router instead of copying its routes
        for r in routes:
            inner = getattr(r, "original_router", None)
            yield from (flatten(inner.routes) if inner is not None else [r])

    checked = set()
    for route in flatten(main.app.router.routes):
        if id(route) in gated or (isinstance(route, Mount) and route.path == "/assets"):
            continue
        assert isinstance(route, APIRoute), route
        checked.add(route.path)
        for method in route.methods:
            if (route.path, method) not in deliberately_public and not _dependency_roles(route.dependant):
                unprotected.append((method, route.path))
    assert {"/", "/api/auth/login", "/clinic", "/api/cases", "/webhooks/results_ready",
            "/api/patient/cases", "/clinic/single"} <= checked and len(checked) >= 30
    assert unprotected == []


# ------------------------------------------------------------------ f) demo pages, dev UI and docs need DEV_MODE

DEV_ONLY = ["/clinic/single", "/clinic/classic", "/dev-ui/", "/docs", "/redoc", "/openapi.json", "/list-apps",
            "/apps/care_pathway/users/clinic/sessions"]


@pytest.mark.parametrize("path", DEV_ONLY)
async def test_dev_pages_are_off_by_default(client, path):
    for who in ("clinic", "doctor", "lab", "patient", "anon"):
        r = await client.role(who).get(path)
        assert r.status_code == 404, (who, path, r.status_code)


@pytest.mark.parametrize("path", DEV_ONLY)
async def test_dev_pages_need_staff_even_in_dev_mode(client, monkeypatch, path):
    monkeypatch.setattr(auth, "DEV_MODE", True)
    assert (await client.clinic.get(path)).status_code < 400
    assert (await client.patient.get(path)).status_code == 403
    assert (await client.anon.get(path)).status_code in (401, 303)


async def test_dev_mode_lets_staff_use_staff_apis_but_never_patients(client, monkeypatch, sid):
    monkeypatch.setattr(auth, "DEV_MODE", True)
    assert (await client.clinic.get("/api/samples")).status_code == 200
    assert (await client.clinic.get("/api/doctor/queue")).status_code == 200
    assert (await client.patient.get("/api/samples")).status_code == 403
    assert (await client.patient.get("/api/cases")).status_code == 403
    assert (await client.patient.get(f"/api/cases/{sid}")).status_code == 403
    assert (await client.patient.post("/webhooks/doctor_decision", json={"session_id": sid, "decision": "approve"})).status_code == 403
    assert (await client.patient.get("/clinic/single")).status_code == 403
    # messaging stays doctor-only even in DEV_MODE
    assert (await client.clinic.get("/api/doctor/messages")).status_code == 403
    assert (await client.lab.post(f"/api/doctor/messages/{sid}", json={"body": "x"})).status_code == 403


# ------------------------------------------------------------------ g) passwords are stored hashed


async def test_passwords_are_stored_as_salted_scrypt_hashes():
    from sqlalchemy import text
    email1, email2, password = _email("h1"), _email("h2"), "Same!Pass123"
    async with _fresh() as c:
        await _register(c, email=email1, password=password, confirm_password=password)
    async with _fresh() as c:
        await _register(c, email=email2, password=password, confirm_password=password)
    async with await auth.db() as s:
        rows = (await s.execute(text("SELECT email, password_hash FROM users WHERE email IN (:a, :b)"),
                                {"a": email1, "b": email2})).all()
    hashes = [h for _, h in rows]
    assert len(hashes) == 2 and all(h.startswith("scrypt$") for h in hashes)
    assert all(password not in h for h in hashes)
    assert hashes[0] != hashes[1]                                      # random salt per password
    assert auth.verify_password(password, hashes[0]) and not auth.verify_password("Same!Pass124", hashes[0])


def test_webhook_token_fixture_is_wired():
    assert auth.WEBHOOK_TOKEN == WEBHOOK_TOKEN


# ------------------------------------------------------------------ lockout countdown, health check, auth page styles


async def _lock(c, email):
    for _ in range(5):
        await c.post("/api/auth/login", json={"email": email, "password": "Wrong!pass1"})
    return await c.post("/api/auth/login", json={"email": email, "password": "Wrong!pass1"})


async def test_lockout_response_looks_the_same_for_registered_and_unknown_emails():
    known = _email("known")
    async with _fresh() as c:
        await _register(c, email=known)
        await c.post("/api/auth/logout")
        a = await _lock(c, known)
        b = await _lock(c, _email("ghost"))
    assert a.status_code == b.status_code == 429
    assert set(a.json()) == set(b.json()) == {"detail", "retry_after_seconds"}
    assert a.json()["detail"] == b.json()["detail"] == auth.LOCKED_ERROR
    assert known not in a.text                                   # nothing about the account
    assert abs(a.json()["retry_after_seconds"] - b.json()["retry_after_seconds"]) <= 2


@pytest.mark.parametrize("who", ["anon", "clinic", "patient"])
async def test_health_is_public_even_with_dev_mode_off(client, who):
    assert auth.DEV_MODE is False
    r = await client.role(who).get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_auth_pages_use_their_own_stylesheet_and_other_screens_do_not(client):
    for page in ("/", "/register"):
        html = (await client.anon.get(page)).text
        assert '/assets/auth.css' in html and '/assets/care.css' not in html, page
        assert "fonts.googleapis" not in html and "<script src=\"http" not in html, page   # no CDNs
    assert (await client.anon.get("/assets/auth.css")).status_code == 200
    for role, page in (("clinic", "/clinic"), ("doctor", "/doctor"), ("lab", "/lab"), ("patient", "/patient")):
        assert "auth.css" not in (await client.role(role).get(page)).text, page
    assert "auth.css" not in (await client.anon.get("/patient/case-x")).text


async def test_the_app_is_branded_sanjeevan(client):
    """Every screen a person sees says Sanjeevan; the old product name is gone from them."""
    login = (await client.anon.get("/")).text
    assert "<title>Sign in · Sanjeevan</title>" in login and "Sign in to Sanjeevan" in login
    assert "AI care pathway coordinator" in login
    assert "Sanjeevan" in (await client.anon.get("/register")).text
    for role, page in (("clinic", "/clinic"), ("doctor", "/doctor"), ("lab", "/lab"), ("patient", "/patient")):
        html = (await client.role(role).get(page)).text
        assert "Sanjeevan" in html and "Care Pathway" not in html, page
    js = (await client.anon.get("/assets/care.js")).text
    assert ">Sanjeevan<small>" in js and "Care Pathway<small>" not in js
    from server import notify
    subject, text, page = notify.build_email("Asha", {"kind": "instructions", "text": "x"}, "http://x/p")
    assert "Sanjeevan" in text and "Sanjeevan" in page and "Care Pathway" not in text + page
    assert main.app.title == "Sanjeevan"
