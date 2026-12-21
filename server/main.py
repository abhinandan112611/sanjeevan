"""FastAPI server: logins, role-based screens, case API, webhooks, patient portal.

Run from the project root:
    uvicorn server.main:app --port 8000
Then open http://127.0.0.1:8000/ and log in (staff accounts: scripts/seed_users.py).

Screens (each needs a login with the right role, enforced on the server):
    /                 login (a logged-in user is sent to their own screen)
    /register         patient self-registration (always creates a PATIENT account)
    /clinic           clinic desk: board, admissions, case files, coordinator chat   clinic_staff
    /doctor           review queue: sign-off, further tests, check-in replies         doctor
    /lab              lab: send results                                              lab_staff
    /patient          the patient's own cases                                        patient
    /patient/<case>   one case for the patient (their login, or the private email link)
                      A patient whose registration is pending/rejected only sees a status page.
    /clinic/single, /clinic/classic, /dev-ui, /docs   only with DEV_MODE=true, staff only

Settings (environment variables or .env):
    GOOGLE_API_KEY     Gemini API key
    SESSION_DB_URI     database for cases AND users; SQLite file by default, or a Supabase
                       postgresql://... URI (Session pooler) when deployed
    SESSION_SECRET     keys the stored hash of each login token (set it; see server/auth.py)
    WEBHOOK_TOKEN      optional: machines may call /webhooks/* with an X-Webhook-Token header
    DEV_MODE           "true" only on your own laptop: demo pages, dev UI and docs for staff
    RESEND_API_KEY, EMAIL_FROM, PUBLIC_BASE_URL   patient emails (see server/notify.py)
"""

import logging
import os
import re
import secrets
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = ROOT / "agents"
DATA_DIR = ROOT / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
SAMPLE_DIR = ROOT / "sample_data"
STATIC_DIR = ROOT / "server" / "static"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(AGENTS_DIR / "care_pathway" / ".env")
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(AGENTS_DIR))

from google.adk.cli.fast_api import get_fast_api_app  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import DatabaseSessionService  # noqa: E402

from care_pathway.agent import root_agent  # noqa: E402
from care_pathway.pathways import PATHWAYS, get_pathway  # noqa: E402
from care_pathway.state_schema import CareStep, initial_state  # noqa: E402
from care_pathway.tools import AUDIT_PREFIX, audit_entry_delta, merged_audit  # noqa: E402
from care_pathway.triage import suggest_pathway  # noqa: E402
from server import auth, messages, notify  # noqa: E402
from server.auth import CLINIC, DOCTOR, LAB, PATIENT, Account, require_dev_staff, require_role  # noqa: E402
from server.resume_handler import CaseRunner, SignalRejected  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

APP_NAME = "care_pathway"      # must match the agent folder name so /dev-ui sees the same cases
USER_ID = "clinic"             # one clinic user; each session is one patient case


def _normalise_db_uri(uri: str) -> str:
    """Accept the plain postgresql:// URI Supabase shows and use the async driver."""
    for prefix in ("postgresql://", "postgres://"):
        if uri.startswith(prefix):
            return "postgresql+asyncpg://" + uri[len(prefix):]
    return uri


SESSION_DB_URI = _normalise_db_uri(os.getenv(
    "SESSION_DB_URI", f"sqlite+aiosqlite:///{(DATA_DIR / 'sessions.db').as_posix()}"
))
# Postgres (Supabase): small pools, and no server-side prepared statements so it also
# works through Supabase's connection pooler.
DB_KWARGS = (
    {"connect_args": {"statement_cache_size": 0}, "pool_size": 3, "max_overflow": 2}
    if SESSION_DB_URI.startswith("postgresql") else {}
)

def parse_allowed_origins(raw: str) -> list[str]:
    """ALLOWED_ORIGINS from .env: comma-separated site addresses, e.g. a dev tunnel's URL.

    ADK rejects (403) any POST whose Origin isn't the server's own loopback address unless
    that origin is listed here. Empty values and trailing slashes are ignored. "*" and ADK's
    "regex:" patterns are never accepted: either could let any site in.
    """
    origins = []
    for value in raw.split(","):
        origin = value.strip().rstrip("/")
        if not origin:
            continue
        if "*" in origin or origin.lower().startswith("regex:"):
            logging.getLogger("care_pathway").warning("Ignoring ALLOWED_ORIGINS entry %r: list exact origins only", origin)
            continue
        origins.append(origin)
    return origins


ALLOWED_ORIGINS = parse_allowed_origins(os.getenv("ALLOWED_ORIGINS", ""))
logging.getLogger("care_pathway").info("ALLOWED_ORIGINS: %s", ALLOWED_ORIGINS or "(none)")


class RestoreForwardedOrigin:
    """Undo a tunnel's Origin rewrite so ADK's origin check sees the browser's real origin.

    A VS Code dev tunnel forwards a POST from its page with Origin and Host rewritten to
    http://localhost:<port>, and the real address only in X-Forwarded-Proto/-Host. ADK then
    compares that Origin with the forwarded address and answers 403. When the forwarded
    address is one listed in ALLOWED_ORIGINS and the Origin is that loopback rewrite, put the
    forwarded address back as the Origin. Any other Origin (a real other site) is left
    untouched, so ADK still rejects it. A web page cannot itself send a loopback Origin
    unless it is served from this machine.
    """

    def __init__(self, app, allowed_origins: list[str]):
        self.app = app
        self.allowed = {o.lower() for o in allowed_origins}

    @staticmethod
    def _is_loopback_origin(origin: str) -> bool:
        from urllib.parse import urlsplit
        try:
            host = (urlsplit(origin).hostname or "").lower()
        except ValueError:
            return False
        return host in ("localhost", "127.0.0.1", "::1")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.allowed:
            headers = dict(scope.get("headers", []))
            origin = headers.get(b"origin", b"").decode("latin-1").strip()
            host = headers.get(b"x-forwarded-host", b"").decode("latin-1").split(",", 1)[0].strip()
            proto = headers.get(b"x-forwarded-proto", b"").decode("latin-1").split(",", 1)[0].strip()
            forwarded = f"{proto}://{host}".lower()
            if origin and host and proto and forwarded in self.allowed and self._is_loopback_origin(origin):
                scope = dict(scope)
                scope["headers"] = [(k, v) for k, v in scope["headers"] if k != b"origin"] + [
                    (b"origin", forwarded.encode("latin-1"))]
        await self.app(scope, receive, send)

# ADK's FastAPI app (agent API + dev UI) backed by the same persistent database.
app: FastAPI = get_fast_api_app(
    agents_dir=str(AGENTS_DIR),
    session_service_uri=SESSION_DB_URI,
    session_db_kwargs=DB_KWARGS or None,
    allow_origins=ALLOWED_ORIGINS or None,
    web=True,
)
# Added after ADK's middleware, so it runs before ADK's origin check.
app.add_middleware(RestoreForwardedOrigin, allowed_origins=ALLOWED_ORIGINS)
app.title = "Sanjeevan"
app.description = "AI care pathway coordinator: clinic, lab, doctor and patient screens on Google ADK and Gemini."
# ADK's app sends "/" to its dev UI; our login page takes "/" instead.
app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != "/"]
# Everything ADK and FastAPI registered so far (dev UI, agent API, /docs): DEV_MODE + staff only.
ADK_ROUTES = list(app.router.routes)
app.add_middleware(auth.DevOnlyGate, routes=ADK_ROUTES)
app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")

# Users and logins live in the same database as the cases.
auth.configure(SESSION_DB_URI, DB_KWARGS)
app.include_router(auth.router)


@app.middleware("http")
async def _no_store(request: Request, call_next):
    """Nothing but the static assets may be cached: after logging out, the browser's Back
    button must not show patient data from its cache."""
    response = await call_next(request)
    if not request.url.path.startswith("/assets/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers.setdefault("Pragma", "no-cache")
    return response


@app.exception_handler(auth.LoginRequired)
async def _to_login(request: Request, exc: auth.LoginRequired):
    return RedirectResponse("/", status_code=303)


@app.exception_handler(auth.PageForbidden)
async def _forbidden_page(request: Request, exc: auth.PageForbidden):
    account = await auth.current_account(request)
    home = auth.HOME.get(account.role, "/") if account else "/"
    return HTMLResponse(
        f"""<!doctype html><meta charset="utf-8"><title>Not allowed</title><link rel="stylesheet" href="/assets/care.css">
<main class="pt" style="max-width:520px;margin:60px auto"><section class="pt-card"><h2>This page isn't for your role</h2>
<p class="pt-status">You're logged in, but this screen belongs to another role.</p>
<p><a class="btn" href="{home}">Go to my screen</a></p></section></main>""", status_code=403)


session_service = DatabaseSessionService(db_url=SESSION_DB_URI, **DB_KWARGS)
runner = Runner(app_name=APP_NAME, agent=root_agent, session_service=session_service)
cases = CaseRunner(runner, session_service, APP_NAME, USER_ID)

# Who may do what. One place to read; every route below uses one of these.
STAFF_VIEW = require_role(CLINIC, DOCTOR, LAB)          # lab gets a reduced view, see _lab_state
CLINIC_ONLY = require_role(CLINIC)
DOCTOR_ONLY = require_role(DOCTOR)
LAB_ONLY = require_role(LAB)
CASE_FILES = require_role(DOCTOR, CLINIC)               # X-ray and uploaded lab report files
PATIENT_ONLY = require_role(PATIENT)                    # approved patients only (see require_role)
ANY_PATIENT = require_role(PATIENT, allow_unapproved=True)   # also pending/rejected: their own status only
# Messaging: strictly doctors, even with DEV_MODE on (clinic and lab staff never get in).
DOCTOR_MESSAGES = require_role(DOCTOR, dev_staff=False)


# ------------------------------------------------------------------ helpers

def _transcript(session, tools_only: bool = False) -> list[dict]:
    out = []
    for ev in session.events or []:
        if not ev.content or not ev.content.parts:
            continue
        text = "".join(p.text or "" for p in ev.content.parts if p.text).strip()
        calls = [c.name for c in (ev.get_function_calls() or [])]
        if tools_only:
            text = ""
        if text or calls:
            out.append({"author": ev.author, "text": text, "tool_calls": calls,
                        "ts": ev.timestamp})
    return out


async def _require_case(session_id: str):
    session = await cases.get(session_id)
    if session is None:
        raise HTTPException(404, f"No case {session_id}")
    return session


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _who(account: Account) -> str:
    return "webhook token" if account is auth.MACHINE else account.label


def _summary_row(session) -> dict:
    """What lists and boards need about one case, without the full record."""
    st = session.state
    log = merged_audit(st)
    patient = st.get("patient") or {}
    pw = get_pathway(st.get("pathway_id", ""))
    alerts = st.get("doctor_alerts") or []
    pending = st.get("pending_follow_up") or {}
    return {
        "session_id": session.id,
        "name": patient.get("name", "(intake)"),
        "age": patient.get("age"),
        "sex": patient.get("sex", ""),
        "pathway_id": st.get("pathway_id", ""),
        "pathway_short": pw.short_name if pw else "",
        "current_step": st.get("current_step", CareStep.INTAKE),
        "since": log[-1]["ts"] if log else None,
        "opened": log[0]["ts"] if log else None,
        "lab_flag": (st.get("lab_findings") or {}).get("result_flag", ""),
        "imaging_level": (st.get("imaging_findings") or {}).get("suspicion_level", ""),
        "alert": alerts[-1]["summary"] if alerts else "",
        "has_email": bool((st.get("contact") or {}).get("email")),
        "linked": bool(st.get("patient_account_id")),
        "suggested_outcome": pending.get("suggested_outcome", ""),
        "urgent": bool(pending.get("urgent")),
        "last_update": session.last_update_time,
        # the latest few audit lines, for the clinic desk's live activity strip
        "recent": [{"actor": a.get("actor"), "event": a.get("event"), "ts": a.get("ts")} for a in log[-4:]],
    }


def _lab_row(session) -> dict:
    """The lab's view of a case in a list: who and what to test, nothing clinical."""
    row = _summary_row(session)
    return {**row, "lab_flag": "", "imaging_level": "", "alert": "", "suggested_outcome": "",
            "urgent": False, "recent": [], "has_email": False, "linked": False}


INTERNAL_KEYS = ("contact", "patient_token", "patient_account_id")


def _public_state(st: dict) -> dict:
    """Full case for doctor and clinic screens: audit merged, internal keys and contact details left out."""
    state = {k: v for k, v in st.items()
             if not k.startswith("_") and not k.startswith(AUDIT_PREFIX) and k not in INTERNAL_KEYS}
    state["audit_log"] = merged_audit(st)
    state["has_email"] = bool((st.get("contact") or {}).get("email"))
    state["linked_account"] = bool(st.get("patient_account_id"))
    return state


LAB_AUDIT = {"lab_agent": "Reading the lab report", "imaging_agent": "Analysing the X-ray",
             "agent": "Coordinator at work", "guard": "An action was blocked"}


def _lab_state(st: dict) -> dict:
    """What the lab needs: who, which tests, where the case is. No findings, decisions or messages."""
    patient = st.get("patient") or {}
    audit = []
    for a in merged_audit(st):
        if a.get("actor") in LAB_AUDIT:
            audit.append({**a, "event": LAB_AUDIT[a["actor"]]})
        elif a.get("actor") == "webhook" and "results_ready" in a.get("event", ""):
            audit.append({**a, "event": "Results received"})
    return {
        "patient": {k: patient.get(k) for k in ("name", "age", "sex") if k in patient},
        "pathway_id": st.get("pathway_id", ""),
        "current_step": st.get("current_step", CareStep.INTAKE),
        "pending_signals": st.get("pending_signals", []),
        "tests_ordered": st.get("tests_ordered", []),
        "audit_log": audit,
    }


def _page(name: str):
    return FileResponse(STATIC_DIR / name, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ screens

@app.get("/clinic", include_in_schema=False, dependencies=[Depends(require_role(CLINIC, page=True))])
async def clinic_ui():
    return _page("clinic.html")


@app.get("/doctor", include_in_schema=False, dependencies=[Depends(require_role(DOCTOR, page=True))])
async def doctor_ui():
    return _page("doctor.html")


@app.get("/lab", include_in_schema=False, dependencies=[Depends(require_role(LAB, page=True))])
async def lab_ui():
    return _page("lab.html")


@app.get("/patient", include_in_schema=False)
async def patient_home(user: Account = Depends(require_role(PATIENT, page=True, allow_unapproved=True))):
    # Pending or rejected registrations see only the "waiting for approval" page.
    return _page("patient_home.html" if user.approved else "patient_pending.html")


@app.get("/patient/{session_id}", include_in_schema=False)
async def patient_ui(session_id: str, request: Request):
    """Public page shell. The data API behind it checks the patient's login or private link."""
    account = await auth.current_account(request)
    if account and account.role == PATIENT and not account.approved:
        return RedirectResponse("/patient", status_code=303)
    return _page("patient.html")


@app.get("/clinic/single", include_in_schema=False, dependencies=[Depends(require_dev_staff())])
async def clinic_single():
    """The earlier one-screen demo console. DEV_MODE only."""
    return _page("single.html")


@app.get("/clinic/classic", include_in_schema=False, dependencies=[Depends(require_dev_staff())])
async def clinic_ui_classic():
    return _page("classic.html")


@app.get("/api/dev-mode", include_in_schema=False, dependencies=[Depends(STAFF_VIEW)])
async def dev_mode():
    """Lets staff screens show the demo-page links only when they work."""
    return {"dev_mode": auth.DEV_MODE}


# ------------------------------------------------------------------ clinic (staff) API

class NewCase(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    age: int = Field(ge=0, le=120)
    sex: str
    phone: str = ""
    email: str = ""
    symptoms: str = Field(min_length=1)
    pathway: str = "tb"
    # Optional id chosen by the screen, so it can follow the agents live while the case is created.
    session_id: str = Field("", pattern=r"^(case-[0-9a-f]{8})?$")
    # Admitting a registered patient: link the case to this account (its email gets the updates).
    patient_user_id: int | None = None
    # The patient already has an open case: staff saw the warning and still want a new one.
    confirm_duplicate: bool = False
    # "Approve and admit" from Registration requests: the PENDING account is approved together
    # with opening this case, never on its own.
    approve_registration: bool = False

    @field_validator("pathway")
    @classmethod
    def known_pathway(cls, value: str) -> str:
        if value not in PATHWAYS:
            raise ValueError(f"Unknown pathway '{value}'. Options: {', '.join(PATHWAYS)}")
        return value

    @field_validator("email")
    @classmethod
    def plausible_email(cls, value: str) -> str:
        value = value.strip().lower()
        if value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("That email address doesn't look right.")
        return value


async def _all_cases() -> list:
    listing = await session_service.list_sessions(app_name=APP_NAME, user_id=USER_ID)
    out = []
    for s in listing.sessions:
        full = await cases.get(s.id)
        if full is not None:
            out.append(full)
    return out


def _open_case_rows(sessions, account_id: int) -> list[dict]:
    """The account's linked cases that are not COMPLETED."""
    rows = []
    for full in sessions:
        st = full.state
        if st.get("patient_account_id") == account_id and st.get("current_step") != CareStep.COMPLETED:
            row = _summary_row(full)
            rows.append({k: row[k] for k in ("session_id", "name", "pathway_short", "current_step", "opened")})
    return rows


@app.post("/api/cases")
async def create_case(body: NewCase, user: Account = Depends(CLINIC_ONLY)):
    state = initial_state()
    state["patient_token"] = secrets.token_urlsafe(16)
    email = body.email
    approving = False
    if body.patient_user_id is not None:
        # Admitting a registered patient: link to exactly that account.
        account = await auth.get_user(body.patient_user_id)
        if account is None or account.role != PATIENT:
            raise HTTPException(404, "No such registered patient.")
        approving = account.status == auth.PENDING and body.approve_registration
        if account.status != auth.APPROVED and not approving:
            raise HTTPException(409, "Use Approve and admit on this patient's registration request." if account.status == auth.PENDING
                                else f"This registration is {account.status}, so the patient can't be admitted.")
        account_id = account.id
        email = email or account.email
        if not body.confirm_duplicate:
            open_rows = _open_case_rows(await _all_cases(), account_id)
            if open_rows:
                return JSONResponse(status_code=409, content={
                    "detail": f"{account.full_name} already has {len(open_rows)} open case"
                              f"{'' if len(open_rows) == 1 else 's'}. Confirm to open another one.",
                    "duplicate": True, "open_cases": open_rows})
    else:
        # Walk-in: a registered patient with this email can see the case after logging in.
        # Staff confirm the patient's identity in person at the desk.
        account_id = await auth.find_patient_id(email)
    state["contact"] = {"email": email} if email else {}
    if account_id:
        state["patient_account_id"] = account_id
    state.update(audit_entry_delta(state, "user", f"Case opened by {_who(user)}"
                                   + ("; linked to a registered patient account" if account_id else "")))
    session_id = body.session_id or f"case-{uuid.uuid4().hex[:8]}"
    if body.session_id and await cases.get(session_id) is not None:
        raise HTTPException(409, "That case id is already taken; try again.")
    session = await session_service.create_session(
        app_name=APP_NAME, user_id=USER_ID, state=state, session_id=session_id,
    )
    emailed = None
    if approving:
        # Approve now that the case exists. If the registration was decided by someone else
        # meanwhile, take the case back out: no admitted-but-pending or approved-but-not-admitted.
        try:
            await auth.set_patient_status(account_id, auth.APPROVED, user)
        except (LookupError, ValueError) as exc:
            await session_service.delete_session(app_name=APP_NAME, user_id=USER_ID, session_id=session.id)
            raise HTTPException(409, f"{exc} The patient was not admitted.")
        emailed, _ = await notify.send_quietly(
            account.email, notify.build_registration_email(account.full_name.split(" ")[0], True, ""))
    # The email address and account id are never sent to the AI; they stay with the server.
    message = (
        "New patient at the front desk. "
        f"Name: {body.name}. Age: {body.age}. Sex: {body.sex}. Phone: {body.phone or 'not given'}. "
        f"Symptoms: {body.symptoms}. Suspected pathway: {body.pathway}. "
        "Please register the patient and order the tests."
    )
    result = await cases.run(session.id, message)
    out = {"session_id": session.id, "linked": bool(account_id), **result}
    if approving:
        out["approved"] = True
        out["approval_emailed"] = emailed
    return out


@app.get("/api/cases")
async def list_cases(user: Account = Depends(STAFF_VIEW)):
    listing = await session_service.list_sessions(app_name=APP_NAME, user_id=USER_ID)
    lab = user.role == LAB
    rows = []
    for s in listing.sessions:
        full = await cases.get(s.id)
        if full is not None:
            rows.append(_lab_row(full) if lab else _summary_row(full))
    rows.sort(key=lambda r: r["last_update"] or 0, reverse=True)
    return rows


@app.get("/api/cases/{session_id}")
async def get_case(session_id: str, user: Account = Depends(STAFF_VIEW)):
    session = await _require_case(session_id)
    if user.role == LAB:
        return {"session_id": session_id, "state": _lab_state(session.state),
                "transcript": _transcript(session, tools_only=True), "steps": CareStep.ALL}
    return {"session_id": session_id, "state": _public_state(session.state),
            "transcript": _transcript(session), "steps": CareStep.ALL}


@app.get("/api/cases/{session_id}/patient-link", dependencies=[Depends(CLINIC_ONLY)])
async def patient_link(session_id: str):
    """Staff can open or copy the patient's private page (the same link the email carries)."""
    session = await _require_case(session_id)
    token = session.state.get("patient_token", "")
    return {"path": f"/patient/{session_id}?t={token}",
            "email_configured": notify.configured(),
            "has_email": bool((session.state.get("contact") or {}).get("email")),
            "linked": bool(session.state.get("patient_account_id"))}


class ChatMessage(BaseModel):
    message: str


@app.post("/api/cases/{session_id}/chat")
async def chat(session_id: str, body: ChatMessage, user: Account = Depends(CLINIC_ONLY)):
    """Clinic staff talk to the coordinator (e.g. to try to skip a gate during the demo)."""
    session = await _require_case(session_id)
    await cases.set_state(session_id, audit_entry_delta(session.state, "user",
                                                        f"{_who(user)} messaged the coordinator"))
    return await cases.run(session_id, body.message)


class TriageRequest(BaseModel):
    symptoms: str


@app.post("/api/triage", dependencies=[Depends(CLINIC_ONLY)])
async def triage(body: TriageRequest):
    """Suggest a pathway from the presenting complaint. Staff confirm or change it."""
    return await suggest_pathway(body.symptoms)


@app.get("/api/pathways", dependencies=[Depends(STAFF_VIEW)])
async def pathways():
    """Everything the screens need to offer a pathway. Adding one to pathways.json is enough."""
    return [p.public() for p in PATHWAYS.values()]


@app.get("/api/samples", dependencies=[Depends(LAB_ONLY)])
async def samples():
    xrays = sorted(p.name for p in (SAMPLE_DIR / "xrays").glob("*")
                   if p.suffix.lower() in {".png", ".jpg", ".jpeg"})
    reports = sorted(p.name for p in (SAMPLE_DIR / "lab_reports").glob("*.txt"))
    return {"xrays": xrays, "lab_reports": reports}


@app.get("/api/samples/lab_reports/{name}", dependencies=[Depends(LAB_ONLY)])
async def sample_report(name: str):
    path = SAMPLE_DIR / "lab_reports" / _safe_name(name)
    if not path.exists():
        raise HTTPException(404)
    return {"text": path.read_text(encoding="utf-8")}


@app.get("/api/cases/{session_id}/xray", include_in_schema=False, dependencies=[Depends(CASE_FILES)])
async def case_xray(session_id: str):
    session = await _require_case(session_id)
    path = session.state.get("xray_path")
    if not path or not Path(path).exists():
        raise HTTPException(404)
    return FileResponse(path)


@app.get("/api/cases/{session_id}/lab_report", include_in_schema=False, dependencies=[Depends(CASE_FILES)])
async def case_lab_report(session_id: str):
    session = await _require_case(session_id)
    path = session.state.get("lab_report_path")
    if not path or not Path(path).exists():
        raise HTTPException(404)
    return FileResponse(path)


# ------------------------------------------------------------------ clinic: registrations and patients

@app.get("/api/clinic/registrations")
async def registration_requests(user: Account = Depends(CLINIC_ONLY)):
    """Patients who registered and are waiting for approval (oldest first), plus approved
    accounts that have no case yet (approved by the old Approve-only button), to admit."""
    rows = [auth.patient_profile(u) for u in await auth.list_patients(auth.PENDING)]
    admitted = {s.state.get("patient_account_id") for s in await _all_cases()}
    waiting = [auth.patient_profile(u) for u in await auth.list_patients(auth.APPROVED) if u.id not in admitted]
    return {"count": len(rows), "requests": rows, "approved_waiting": waiting}


class Rejection(BaseModel):
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def not_blank(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("Give a reason (at least 3 characters).")
        return value


async def _decide_registration(user_id: int, status: str, staff: Account, reason: str = "") -> dict:
    try:
        u = await auth.set_patient_status(user_id, status, staff, reason)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    first = u.full_name.split(" ")[0]
    ok, detail = await notify.send_quietly(
        u.email, notify.build_registration_email(first, status == auth.APPROVED, reason))
    return {"patient": auth.patient_profile(u), "emailed": ok, "audit": await auth.account_audit(u.id)}


# There is no approve-only endpoint: a registration is approved only by admitting the patient
# (POST /api/cases with approve_registration), so nobody is approved without a case.


@app.post("/api/clinic/registrations/{user_id}/reject")
async def reject_registration(user_id: int, body: Rejection, user: Account = Depends(CLINIC_ONLY)):
    return await _decide_registration(user_id, auth.REJECTED, user, body.reason)


@app.get("/api/clinic/patients")
async def registered_patients(q: str = "", user: Account = Depends(CLINIC_ONLY)):
    """Admitted patients: everyone with at least one case. A registered patient is one entry
    (all their linked cases); a walk-in is one entry per case. Searchable by name, email or phone."""
    sessions = sorted(await _all_cases(), key=lambda s: _summary_row(s)["opened"] or "")
    by_account: dict[int, list] = {}
    rows = []
    for s in sessions:
        acc = s.state.get("patient_account_id")
        if acc:
            by_account.setdefault(acc, []).append(s)
        else:
            patient = s.state.get("patient") or {}
            rows.append({"id": None, "kind": "walk_in",
                         "full_name": patient.get("name") or "Unregistered patient",
                         "email": (s.state.get("contact") or {}).get("email", ""),
                         "phone": patient.get("phone") or "", "date_of_birth": None,
                         "age": patient.get("age"), "sex": patient.get("sex") or "", "cases": [s]})
    for acc, own in by_account.items():
        u = await auth.get_user(acc)
        if u is None:
            continue
        rows.append({**auth.patient_profile(u), "kind": "registered", "cases": own})
    out = []
    for r in rows:
        own = r.pop("cases")
        latest = _summary_row(own[-1])
        r["latest_case"] = {k: latest[k] for k in ("session_id", "pathway_short", "current_step", "opened")}
        r["case_count"] = len(own)
        r["open_cases"] = [c for c in (_summary_row(s) for s in own) if c["current_step"] != CareStep.COMPLETED]
        r["open_cases"] = [{k: c[k] for k in ("session_id", "name", "pathway_short", "current_step", "opened")}
                           for c in r["open_cases"]]
        out.append(r)
    query = q[:100].strip().lower()
    if query:
        digits = re.sub(r"\D", "", query)
        out = [r for r in out if query in r["full_name"].lower() or query in (r["email"] or "").lower()
               or (len(digits) >= 3 and digits in re.sub(r"\D", "", r["phone"] or ""))]
    out.sort(key=lambda r: r["full_name"].lower())
    return out


@app.get("/api/clinic/patients/{user_id}")
async def registered_patient(user_id: int, user: Account = Depends(CLINIC_ONLY)):
    """Pre-fill for the intake form, plus any open cases (for the duplicate warning)."""
    u = await auth.get_user(user_id)
    if u is None or u.role != PATIENT:
        raise HTTPException(404, "No such registered patient.")
    p = auth.patient_profile(u)
    p["open_cases"] = _open_case_rows(await _all_cases(), u.id)
    return p


# ------------------------------------------------------------------ doctor API

@app.get("/api/doctor/queue", dependencies=[Depends(DOCTOR_ONLY)])
async def doctor_queue():
    """Cases waiting for the doctor: sign-offs, check-ins to reply to, and escalations."""
    listing = await session_service.list_sessions(app_name=APP_NAME, user_id=USER_ID)
    review, follow_ups, alerts, recent = [], [], [], []
    for s in listing.sessions:
        full = await cases.get(s.id)
        if full is None:
            continue
        row = _summary_row(full)
        step = row["current_step"]
        if step == CareStep.AWAITING_DOCTOR_REVIEW:
            review.append(row)
        elif step == CareStep.AWAITING_DOCTOR_FOLLOW_UP:
            follow_ups.append(row)
        elif step == CareStep.ESCALATED:
            alerts.append(row)
        elif (full.state.get("doctor_decision") or {}).get("decision"):
            recent.append(row)
    review.sort(key=lambda r: r["since"] or "")             # longest waiting first
    follow_ups.sort(key=lambda r: r["since"] or "")
    follow_ups.sort(key=lambda r: not r["urgent"])          # possible warning signs on top
    alerts.sort(key=lambda r: r["since"] or "", reverse=True)
    recent.sort(key=lambda r: r["last_update"] or 0, reverse=True)
    return {"review": review, "follow_ups": follow_ups, "alerts": alerts, "recent": recent[:10]}


# ------------------------------------------------------------------ patient portal API
# A patient reaches a case in one of two ways:
#   - logged in as a patient account the case is linked to, or
#   - with the private link from their email: /patient/<case>?t=<token> (no account needed).
# Both show only what the patient may see: their own messages and a plain status.

PATIENT_STATUS = {
    CareStep.INTAKE: "We are registering you.",
    CareStep.TESTS_ORDERED: "Please get your tests done. We will contact you once your doctor has reviewed the results.",
    CareStep.RESULTS_RECEIVED: "Your results have reached the clinic. Your doctor will review them.",
    CareStep.AWAITING_DOCTOR_REVIEW: "Your results have reached the clinic. Your doctor is reviewing them.",
    CareStep.DOCTOR_APPROVED: "Your doctor has reviewed your results. A message is on its way.",
    CareStep.TREATMENT_ACTIVE: "You are on your treatment plan. Please check in below.",
    CareStep.FOLLOW_UP_DUE: "Thanks, your check-in has been received.",
    CareStep.AWAITING_DOCTOR_FOLLOW_UP: "Your doctor is reviewing your check-in.",
    CareStep.ESCALATED: "Your care team has been alerted and a doctor will contact you.",
    CareStep.COMPLETED: "Your care pathway is complete. Take care!",
}

NOT_YOURS = "This link is not valid. Please use the link from your email, or log in."


async def _patient_case(session_id: str, token: str, request: Request):
    """The case, if this caller may see it as the patient. Otherwise 404 (never reveals which cases exist)."""
    session = await cases.get(session_id)
    if session is None:
        raise HTTPException(404, NOT_YOURS)
    expected = session.state.get("patient_token", "")
    account = await auth.current_account(request)
    if account and account.role == PATIENT and not account.approved:
        # pending or rejected: no case data at all, whichever way they came in
        raise HTTPException(403, auth.REJECTED_MSG if account.status == auth.REJECTED else auth.NOT_APPROVED)
    if token and expected and secrets.compare_digest(expected.encode(), token.encode()):
        return session, "email link"
    if account and account.role == PATIENT and session.state.get("patient_account_id") == account.id:
        return session, f"{account.full_name} (patient)"
    raise HTTPException(404, NOT_YOURS)


def _patient_summary(session) -> dict:
    st = session.state
    step = st.get("current_step", CareStep.INTAKE)
    pw = get_pathway(st.get("pathway_id", ""))
    log = merged_audit(st)
    return {
        "session_id": session.id,
        "care_plan": pw.name.replace("Suspected ", "").capitalize() if pw else "",
        "status": PATIENT_STATUS.get(step, ""),
        "step": step,
        "opened": log[0]["ts"] if log else None,
        "messages": len(st.get("patient_inbox", [])),
        "can_check_in": step == CareStep.TREATMENT_ACTIVE,
    }


@app.get("/api/patient/status")
async def my_status(user: Account = Depends(ANY_PATIENT)):
    """The only patient API open to a pending or rejected registration: their own status."""
    u = await auth.get_user(user.id)
    return {"name": u.full_name, "status": u.status,
            "rejection_reason": u.rejection_reason if u.status == auth.REJECTED else None,
            "registered_at": auth.patient_profile(u)["registered_at"]}


@app.get("/api/patient/cases")
async def my_cases(user: Account = Depends(PATIENT_ONLY)):
    """The logged-in patient's linked cases (newest first), with unread doctor messages."""
    rows = []
    for full in await _all_cases():
        if full.state.get("patient_account_id") == user.id:
            rows.append((full.last_update_time or 0, _patient_summary(full)))
    out = [r for _, r in sorted(rows, key=lambda x: x[0], reverse=True)]
    unread = await messages.unread_for_patient([r["session_id"] for r in out])
    for r in out:
        r["unread"] = unread.get(r["session_id"], 0)
    return out


@app.get("/api/patient/{session_id}")
async def patient_view(session_id: str, request: Request, t: str = ""):
    session, _ = await _patient_case(session_id, t, request)
    st = session.state
    step = st.get("current_step", CareStep.INTAKE)
    pw = get_pathway(st.get("pathway_id", ""))
    first = ((st.get("patient") or {}).get("name") or "").split(" ")[0]
    return {
        "first_name": first,
        "care_plan": pw.name.replace("Suspected ", "").capitalize() if pw else "",
        "status": PATIENT_STATUS.get(step, ""),
        "step": step,
        "messages": st.get("patient_inbox", []),
        "can_check_in": step == CareStep.TREATMENT_ACTIVE,
        "check_in_examples": pw.example_check_ins if pw else {},
    }


class PatientCheckIn(BaseModel):
    check_in: str = Field(min_length=2, max_length=2000)


@app.post("/api/patient/{session_id}/check-in")
async def patient_check_in(session_id: str, body: PatientCheckIn, request: Request, t: str = ""):
    _, via = await _patient_case(session_id, t, request)
    try:
        result = await cases.resume(
            session_id, signal="follow_up_due",
            state_delta={"current_step": CareStep.FOLLOW_UP_DUE, "latest_check_in": body.check_in},
            message="SYSTEM EVENT: A patient check-in has arrived. Assess it.",
            who=f"the patient via {via}" if via == "email link" else via,
        )
    except SignalRejected:
        raise HTTPException(409, "Check-ins are not open right now.")
    return {"ok": result.get("error") is None,
            "error": "The care team could not process your check-in right now. Please try again shortly."
            if result.get("error") else None}


# ------------------------------------------------------------------ webhooks (external events)
# Each accepts the matching logged-in role, or a machine call with X-Webhook-Token
# when WEBHOOK_TOKEN is set in .env.

REPORT_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".pdf"}


@app.post("/webhooks/results_ready")
async def results_ready(
    session_id: str = Form(...),
    lab_report_text: str = Form(""),
    sample_xray: str = Form(""),
    xray: UploadFile | None = File(None),
    lab_report_file: UploadFile | None = File(None),
    user: Account = Depends(require_role(LAB, webhook=True)),
):
    """Called by the lab system (or the lab screen) when test results are available."""
    await _require_case(session_id)
    xray_path = ""
    if xray is not None and xray.filename:
        if Path(xray.filename).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise HTTPException(422, "The X-ray must be a PNG, JPG or WEBP image.")
        dest = UPLOAD_DIR / f"{session_id}_xray_{_safe_name(xray.filename)}"
        dest.write_bytes(await xray.read())
        xray_path = str(dest)
    elif sample_xray:
        candidate = SAMPLE_DIR / "xrays" / _safe_name(sample_xray)
        if candidate.exists():
            xray_path = str(candidate)

    report_path = ""
    if lab_report_file is not None and lab_report_file.filename:
        if Path(lab_report_file.filename).suffix.lower() not in REPORT_TYPES:
            raise HTTPException(422, "The lab report must be a photo (PNG, JPG, WEBP) or a PDF.")
        dest = UPLOAD_DIR / f"{session_id}_report_{_safe_name(lab_report_file.filename)}"
        dest.write_bytes(await lab_report_file.read())
        report_path = str(dest)
    if not lab_report_text.strip() and not report_path:
        raise HTTPException(422, "Send the lab report as text or as a photo/PDF.")

    try:
        return await cases.resume(
            session_id,
            signal="results_ready",
            state_delta={
                "current_step": CareStep.RESULTS_RECEIVED,
                "lab_report_text": lab_report_text,
                "lab_report_path": report_path,
                "xray_path": xray_path,
                "imaging_findings": {},
                "lab_findings": {},
            },
            message="SYSTEM EVENT: Test results have arrived. Continue the pathway.",
            who=_who(user),
        )
    except SignalRejected as exc:
        raise HTTPException(409, str(exc))


def _doctor_name(user: Account, supplied: str) -> str:
    """The logged-in doctor's own name; a free-text name is only used for machine calls."""
    return user.full_name if user is not auth.MACHINE else (supplied.strip() or "Doctor")


class DoctorDecision(BaseModel):
    session_id: str
    decision: Literal["approve", "more_tests"]
    notes: str = ""
    doctor_name: str = "Doctor"      # ignored for a logged-in doctor


@app.post("/webhooks/doctor_decision")
async def doctor_decision(body: DoctorDecision, user: Account = Depends(require_role(DOCTOR, webhook=True))):
    """Called when the doctor signs off (human-in-the-loop approval gate)."""
    decision = {"decision": body.decision, "notes": body.notes, "doctor": _doctor_name(user, body.doctor_name)}
    if body.decision == "approve":
        delta = {"current_step": CareStep.DOCTOR_APPROVED, "doctor_decision": decision}
        message = "SYSTEM EVENT: The doctor has approved a plan. Continue the pathway."
    else:
        # Loop back to the results gate: the case sleeps again until new results arrive.
        delta = {
            "current_step": CareStep.TESTS_ORDERED,
            "pending_signals": ["results_ready"],
            "doctor_decision": decision,
            "imaging_findings": {},
            "lab_findings": {},
            "doctor_summary": {},
            "lab_report_path": "",
        }
        message = ("SYSTEM EVENT: The doctor requested more tests. The case is waiting "
                   "for new results. Acknowledge briefly.")
    try:
        return await cases.resume(body.session_id, "doctor_decision", delta, message, who=_who(user))
    except SignalRejected as exc:
        raise HTTPException(409, str(exc))


class CheckIn(BaseModel):
    session_id: str
    check_in: str


@app.post("/webhooks/follow_up_due")
async def follow_up_due(body: CheckIn, user: Account = Depends(require_role(webhook=True, dev_staff=True))):
    """Called by a scheduler (weekly/monthly) with the patient's check-in answers.

    Machine calls only (X-Webhook-Token); patients check in through /api/patient/<case>/check-in.
    """
    try:
        return await cases.resume(
            body.session_id,
            signal="follow_up_due",
            state_delta={"current_step": CareStep.FOLLOW_UP_DUE, "latest_check_in": body.check_in},
            message="SYSTEM EVENT: A patient check-in has arrived. Assess it.",
            who=_who(user),
        )
    except SignalRejected as exc:
        raise HTTPException(409, str(exc))


FOLLOW_UP_NEXT_STEP = {
    "continue": CareStep.TREATMENT_ACTIVE,
    "completed": CareStep.COMPLETED,
    "escalate": CareStep.ESCALATED,
}


class DoctorFollowUp(BaseModel):
    session_id: str
    outcome: Literal["continue", "completed", "escalate"]
    reply: str = Field(min_length=1, max_length=4000)
    doctor_name: str = "Doctor"      # ignored for a logged-in doctor

    @field_validator("reply")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Write a reply for the patient.")
        return value


@app.post("/webhooks/doctor_follow_up")
async def doctor_follow_up(body: DoctorFollowUp, user: Account = Depends(require_role(DOCTOR, webhook=True))):
    """The doctor reviews a check-in and replies. The patient gets exactly the doctor's text.

    No AI runs here: the doctor did this step, so the state is written directly.
    """
    session = await _require_case(body.session_id)
    st = session.state
    if st.get("current_step") != CareStep.AWAITING_DOCTOR_FOLLOW_UP:
        raise HTTPException(409, f"Case is in {st.get('current_step')}; it is not waiting for a "
                                 "doctor's reply to a check-in.")
    pending = st.get("pending_follow_up") or {}
    doctor = _doctor_name(user, body.doctor_name)
    now = _now()
    step = FOLLOW_UP_NEXT_STEP[body.outcome]

    delta: dict = {
        "current_step": step,
        "pending_signals": ["follow_up_due"] if step == CareStep.TREATMENT_ACTIVE else [],
        "pending_follow_up": {},
        # exactly what the doctor wrote, no rewriting
        "patient_inbox": list(st.get("patient_inbox", [])) + [
            {"ts": now, "kind": "doctor_reply", "text": body.reply, "from": doctor}],
        "follow_ups": list(st.get("follow_ups", [])) + [{
            "ts": now,
            "check_in": pending.get("check_in", st.get("latest_check_in", "")),
            "suggested_outcome": pending.get("suggested_outcome", ""),
            "summary": pending.get("summary", ""),
            "outcome": body.outcome,
            "reply": body.reply,
            "doctor": doctor,
        }],
    }
    if body.outcome == "escalate" and not pending.get("urgent"):
        # the AI already raised an alert when it suggested escalating; otherwise add one now
        delta["doctor_alerts"] = list(st.get("doctor_alerts", [])) + [
            {"ts": now, "summary": f"Escalated by {doctor} after a check-in: {pending.get('check_in', '')}"}]
    label = {"continue": "continue treatment", "completed": "course completed",
             "escalate": "escalated"}[body.outcome]
    delta.update(audit_entry_delta(st, "doctor", f"{doctor} replied to the check-in ({label})"))
    try:
        result = await cases.apply_signal(body.session_id, "doctor_follow_up", delta, who=_who(user))
    except SignalRejected as exc:
        raise HTTPException(409, str(exc))
    # The reply also goes into the case's message thread, signed by the doctor.
    sender = user if user is not auth.MACHINE else Account(id=0, email="", full_name=doctor, role=DOCTOR)
    await messages.add(body.session_id, sender, body.reply, kind=messages.KIND_CHECK_IN_REPLY)
    return {**result, "new_step": step}


# ------------------------------------------------------------------ doctor <-> patient messages
# Stored in the case_messages table, never in the agent's session state: no AI runs and the
# AI never replies. Only a logged-in, approved patient whose account the case is linked to,
# and doctors, can read or write. The thread is read-only once the case is COMPLETED.

def _parse_ts(ts: str | None) -> datetime:
    try:
        d = datetime.fromisoformat((ts or "").replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


async def _thread(session) -> list[dict]:
    """The case's messages in time order: care-team inbox messages, doctors and the patient."""
    rows = await messages.thread(session.id)
    replies = {m["body"] for m in rows if m["kind"] == messages.KIND_CHECK_IN_REPLY}
    items = [{**m, "source": "message"} for m in rows]
    for i, m in enumerate(session.state.get("patient_inbox", []) or []):
        if m.get("kind") == "doctor_reply" and m.get("text") in replies:
            continue                     # already in the thread as the doctor's own message
        doctor = m.get("kind") == "doctor_reply" and m.get("from")
        items.append({"id": f"inbox-{i}", "from_role": "doctor" if doctor else "care_team",
                      "from": m.get("from") if doctor else "Care team", "body": m.get("text", ""),
                      "kind": m.get("kind", ""), "ts": m.get("ts"), "source": "inbox"})
    items.sort(key=lambda m: _parse_ts(m["ts"]))
    return items


def _thread_state(session) -> dict:
    st = session.state
    closed = st.get("current_step") == CareStep.COMPLETED
    linked = bool(st.get("patient_account_id"))
    return {"read_only": closed or not linked,
            "read_only_reason": "This case is closed, so the conversation is read-only." if closed
            else "" if linked else "This case isn't linked to a patient account, so messages can't be sent.",
            "max_length": messages.MAX_LENGTH}


class NewMessage(BaseModel):
    body: str = Field(min_length=1, max_length=messages.MAX_LENGTH)

    @field_validator("body")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Write a message first.")
        return value.strip()


async def _patients_own_case(session_id: str, user: Account):
    """Only the logged-in (approved) patient whose account this case is linked to. 404 otherwise."""
    session = await cases.get(session_id)
    if session is None or session.state.get("patient_account_id") != user.id:
        raise HTTPException(404, NOT_YOURS)
    return session


@app.get("/api/patient/{session_id}/messages")
async def patient_messages(session_id: str, user: Account = Depends(PATIENT_ONLY)):
    session = await _patients_own_case(session_id, user)
    await messages.mark_read(session_id, PATIENT)
    return {"messages": await _thread(session), **_thread_state(session),
            "daily_limit": messages.PATIENT_DAILY_LIMIT}


@app.post("/api/patient/{session_id}/messages")
async def patient_send_message(session_id: str, body: NewMessage, user: Account = Depends(PATIENT_ONLY)):
    session = await _patients_own_case(session_id, user)
    if _thread_state(session)["read_only"]:
        raise HTTPException(409, _thread_state(session)["read_only_reason"])
    if await messages.sent_by_patient_last_day(user.id) >= messages.PATIENT_DAILY_LIMIT:
        raise HTTPException(429, f"You can send up to {messages.PATIENT_DAILY_LIMIT} messages a day. "
                                 "Please call the clinic if it can't wait.")
    return await messages.add(session_id, user, body.body)


@app.get("/api/doctor/messages")
async def doctor_messages(user: Account = Depends(DOCTOR_MESSAGES)):
    """Cases with messages, newest first, with unread patient messages per case and in total."""
    rows = []
    for r in await messages.doctor_overview():
        session = await cases.get(r["case_id"])
        if session is None:
            continue
        s = _summary_row(session)
        rows.append({**r, "session_id": session.id, "name": s["name"], "pathway_short": s["pathway_short"],
                     "current_step": s["current_step"]})
    return {"total_unread": sum(r["unread"] for r in rows), "cases": rows}


@app.get("/api/doctor/messages/{session_id}")
async def doctor_thread(session_id: str, user: Account = Depends(DOCTOR_MESSAGES)):
    session = await _require_case(session_id)
    await messages.mark_read(session_id, DOCTOR)
    return {"messages": await _thread(session), **_thread_state(session)}


@app.post("/api/doctor/messages/{session_id}")
async def doctor_send_message(session_id: str, body: NewMessage, user: Account = Depends(DOCTOR_MESSAGES)):
    session = await _require_case(session_id)
    state = _thread_state(session)
    if state["read_only"]:
        raise HTTPException(409, state["read_only_reason"])
    msg = await messages.add(session_id, user, body.body)
    # Tell the patient there is a message (never what it says); skipped if email isn't set up.
    patient = await auth.get_user(session.state["patient_account_id"])
    if patient is not None:
        await notify.send_quietly(patient.email, notify.build_new_message_email(
            patient.full_name.split(" ")[0], session_id))
    return msg
