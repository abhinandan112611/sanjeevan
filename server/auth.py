"""Logins, roles and server-side access control.

Users, login sessions and login throttling live in the SAME database as the cases
(SQLite data/sessions.db by default, Postgres when SESSION_DB_URI is set).

Roles:
    doctor        the doctor screen (/doctor)
    clinic_staff  the clinic desk (/clinic)
    lab_staff     the lab screen (/lab)
    patient       only their own linked cases (/patient)

Every page and /api route of ours declares who may use it with require_role(...).
ADK's own routes (dev UI, agent API) and the API docs are switched off unless
DEV_MODE=true, and even then need a staff login (see DevOnlyGate).

Settings (.env):
    SESSION_SECRET  keys the hash of every login token stored in the database
    WEBHOOK_TOKEN   lets machines (a lab system, a scheduler) call the webhooks
                    with an X-Webhook-Token header
    DEV_MODE        "true" turns on the demo pages, /dev-ui and /docs for staff, and lets
                    any staff login use all staff APIs. Never on a deployment.
"""

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy import Date, DateTime, Integer, String, Text, delete, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

logger = logging.getLogger("care_pathway.auth")

STATIC_DIR = Path(__file__).resolve().parent / "static"

# ------------------------------------------------------------------ roles

DOCTOR, CLINIC, LAB, PATIENT = "doctor", "clinic_staff", "lab_staff", "patient"
STAFF = frozenset({DOCTOR, CLINIC, LAB})
ROLES = STAFF | {PATIENT}
HOME = {DOCTOR: "/doctor", CLINIC: "/clinic", LAB: "/lab", PATIENT: "/patient"}

# Account status. Patients who register themselves start PENDING until clinic staff approve them;
# staff accounts (and patient accounts from before approvals existed) are APPROVED.
PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"
STATUSES = (PENDING, APPROVED, REJECTED)
ROLE_LABEL = {DOCTOR: "Doctor", CLINIC: "Clinic staff", LAB: "Lab staff", PATIENT: "Patient"}

# ------------------------------------------------------------------ settings

COOKIE = "cp_session"
SESSION_HOURS = 8
MAX_FAILED = 5
LOCK_MINUTES = 15


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


SESSION_SECRET = os.getenv("SESSION_SECRET", "")
if not SESSION_SECRET or SESSION_SECRET.startswith("paste-"):     # missing, or the .env.example placeholder
    SESSION_SECRET = secrets.token_urlsafe(32)
    logger.warning("SESSION_SECRET is not set; generated a temporary one. Everyone is logged out "
                   "when the server restarts. Set SESSION_SECRET in .env.")
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", "")
DEV_MODE = _flag("DEV_MODE")
DEV_MODE_WARNING = ("DEV_MODE is on: staff logins can use all staff APIs. "
                    "Never enable this on a deployment.")
if DEV_MODE:
    logger.warning(DEV_MODE_WARNING)
    print(f"\n*** WARNING: {DEV_MODE_WARNING} ***\n", flush=True)


def _utcnow() -> datetime:
    """Naive UTC (SQLite stores no time zone). Tests replace this to move the clock."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ------------------------------------------------------------------ tables


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(20))
    phone: Mapped[str] = mapped_column(String(20), default="")
    date_of_birth: Mapped[date | None] = mapped_column(Date, nullable=True)
    sex: Mapped[str] = mapped_column(String(10), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default=APPROVED, server_default=APPROVED)
    approved_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)


class AccountAudit(Base):
    """Who approved or rejected which registration, and when."""
    __tablename__ = "account_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    action: Mapped[str] = mapped_column(String(30))
    actor_user_id: Mapped[int] = mapped_column(Integer)
    actor_name: Mapped[str] = mapped_column(String(100))
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime)


class LoginSession(Base):
    """One row per login. Only an HMAC of the cookie's token is stored."""
    __tablename__ = "login_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class LoginAttempt(Base):
    """Failed-login counter for emails with no account, so lockout looks the same for every email."""
    __tablename__ = "login_attempts"
    email: Mapped[str] = mapped_column(String(254), primary_key=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# ------------------------------------------------------------------ database

_engine: AsyncEngine | None = None
_sessions: async_sessionmaker | None = None
_ready = False
_ready_lock = asyncio.Lock()


def configure(db_uri: str, engine_kwargs: dict | None = None) -> None:
    """Point the user store at the app's database (called once by server/main.py)."""
    global _engine, _sessions, _ready
    _engine = create_async_engine(db_uri, **(engine_kwargs or {}))
    _sessions = async_sessionmaker(_engine, expire_on_commit=False)
    _ready = False


# Columns added after the first release. create_all() never alters an existing table, so an
# existing database (e.g. data/sessions.db) gets them here. The DEFAULT makes every account that
# already exists APPROVED, so current patients keep their access.
_ADDED_USER_COLUMNS = {
    "status": "VARCHAR(20) NOT NULL DEFAULT 'approved'",
    "approved_by": "VARCHAR(100)",
    "approved_at": "{ts}",
    "rejection_reason": "VARCHAR(500)",
}


def _migrate(conn) -> list[str]:
    """Adds any missing users columns. Safe to run every start; returns the columns it added."""
    have = {c["name"] for c in inspect(conn).get_columns("users")}
    ts = "TIMESTAMP" if conn.dialect.name == "postgresql" else "DATETIME"
    added = []
    for name, ddl in _ADDED_USER_COLUMNS.items():
        if name not in have:
            exists = " IF NOT EXISTS" if conn.dialect.name == "postgresql" else ""
            conn.execute(text(f"ALTER TABLE users ADD COLUMN{exists} {name} {ddl.format(ts=ts)}"))
            added.append(name)
    if added:
        logger.info("Database migration: added users columns %s (existing accounts set to approved)", added)
    return added


async def db():
    """An async DB session; creates the tables (and adds new columns) on first use."""
    global _ready
    if _sessions is None:
        raise RuntimeError("auth.configure() was not called")
    if not _ready:
        async with _ready_lock:
            if not _ready:
                async with _engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                    await conn.run_sync(_migrate)
                _ready = True
    return _sessions()


# ------------------------------------------------------------------ passwords

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=32, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt),
                            n=int(n), r=int(r), p=int(p), dklen=len(expected) // 2)
        return hmac.compare_digest(dk.hex(), expected)
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = hash_password(secrets.token_urlsafe(12))   # keeps unknown-email logins as slow as real ones


# ------------------------------------------------------------------ validation

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+91)?([6-9]\d{9})")
SEXES = ("Male", "Female", "Other")


def normalise_email(value) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def email_error(email: str) -> str:
    if not email:
        return "Enter your email address."
    if len(email) > 254:
        return "Email must be 254 characters or fewer."
    if not EMAIL_RE.fullmatch(email):
        return "Enter a valid email address, like name@example.com."
    return ""


def password_strength_error(password: str) -> str:
    if not password:
        return "Choose a password."
    if len(password) < 8 or len(password) > 128:
        return "Password must be 8 to 128 characters."
    missing = [label for test, label in (
        (lambda c: c.isupper(), "an uppercase letter"), (lambda c: c.islower(), "a lowercase letter"),
        (lambda c: c.isdigit(), "a digit"), (lambda c: not c.isalnum() and not c.isspace(), "a symbol"),
    ) if not any(test(c) for c in password)]
    return "Password needs " + ", ".join(missing) + "." if missing else ""


def validate_login(body: dict) -> tuple[dict, str, str]:
    email = normalise_email(body.get("email"))
    password = body.get("password") if isinstance(body.get("password"), str) else ""
    errors = {}
    if e := email_error(email):
        errors["email"] = e
    if not password:
        errors["password"] = "Enter your password."
    elif len(password) > 128:
        errors["password"] = "Password must be 128 characters or fewer."
    return errors, email, password


def validate_registration(body: dict) -> tuple[dict, dict]:
    """Returns (errors by field, cleaned values). Any 'role' in the body is ignored."""
    s = lambda k: body.get(k).strip() if isinstance(body.get(k), str) else ""  # noqa: E731
    errors, clean = {}, {}

    name = re.sub(r"\s+", " ", s("full_name"))
    if not name:
        errors["full_name"] = "Enter your full name."
    elif not 2 <= len(name) <= 100:
        errors["full_name"] = "Name must be 2 to 100 characters."
    elif not all(c.isalpha() or c in " .'-" for c in name) or not any(c.isalpha() for c in name):
        errors["full_name"] = "Use letters, spaces and . ' - only."
    clean["full_name"] = name

    email = normalise_email(body.get("email"))
    if e := email_error(email):
        errors["email"] = e
    clean["email"] = email

    phone = re.sub(r"[\s-]", "", s("phone"))
    m = PHONE_RE.fullmatch(phone)
    if not phone:
        errors["phone"] = "Enter your mobile number."
    elif not m:
        errors["phone"] = "Enter a 10-digit Indian mobile number starting with 6-9 (optionally +91)."
    clean["phone"] = f"+91{m.group(1)}" if m else ""

    dob_raw = s("date_of_birth")
    dob = None
    try:
        dob = date.fromisoformat(dob_raw) if dob_raw else None
    except ValueError:
        pass
    today = _utcnow().date()
    if not dob_raw:
        errors["date_of_birth"] = "Enter your date of birth."
    elif dob is None:
        errors["date_of_birth"] = "Enter a real date."
    elif dob >= today:
        errors["date_of_birth"] = "Date of birth must be in the past."
    else:
        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        if age > 120:
            errors["date_of_birth"] = "Age must be between 0 and 120."
    clean["date_of_birth"] = dob

    sex = s("sex")
    if sex not in SEXES:
        errors["sex"] = "Choose Male, Female or Other."
    clean["sex"] = sex

    password = body.get("password") if isinstance(body.get("password"), str) else ""
    if e := password_strength_error(password):
        errors["password"] = e
    confirm = body.get("confirm_password") if isinstance(body.get("confirm_password"), str) else ""
    if not confirm:
        errors["confirm_password"] = "Type your password again."
    elif confirm != password:
        errors["confirm_password"] = "Passwords don't match."
    clean["password"] = password
    return errors, clean


# ------------------------------------------------------------------ accounts


@dataclass(frozen=True)
class Account:
    """The logged-in user as the routes see it (never carries the password hash)."""
    id: int
    email: str
    full_name: str
    role: str
    status: str = APPROVED

    @property
    def approved(self) -> bool:
        return self.status == APPROVED

    @property
    def label(self) -> str:
        return f"{self.full_name} ({self.role})"

    def public(self) -> dict:
        return {"name": self.full_name, "role": self.role, "role_label": ROLE_LABEL.get(self.role, self.role),
                "home": HOME.get(self.role, "/"), "status": self.status}


MACHINE = Account(id=0, email="", full_name="Webhook token", role="machine")


def _account(u: User) -> Account:
    return Account(id=u.id, email=u.email, full_name=u.full_name, role=u.role, status=u.status or APPROVED)


async def create_user(email: str, password: str, full_name: str, role: str, phone: str = "",
                      date_of_birth: date | None = None, sex: str = "", status: str = APPROVED) -> Account:
    """Creates an account. Raises ValueError if the email is taken.

    Staff accounts are always APPROVED; only a patient account can start PENDING.
    """
    if role not in ROLES:
        raise ValueError(f"Unknown role {role}")
    if status not in STATUSES:
        raise ValueError(f"Unknown status {status}")
    if role != PATIENT:
        status = APPROVED
    pw_hash = await asyncio.to_thread(hash_password, password)
    async with await db() as s:
        user = User(email=normalise_email(email), password_hash=pw_hash, full_name=full_name, role=role,
                    phone=phone, date_of_birth=date_of_birth, sex=sex, created_at=_utcnow(),
                    failed_attempts=0, status=status)
        s.add(user)
        try:
            await s.commit()
        except IntegrityError:
            await s.rollback()
            raise ValueError("email already registered") from None
        return _account(user)


async def find_user(email: str) -> User | None:
    async with await db() as s:
        return (await s.execute(select(User).where(User.email == normalise_email(email)))).scalar_one_or_none()


async def get_user(user_id: int) -> User | None:
    async with await db() as s:
        return await s.get(User, user_id)


def age_on(dob: date | None, today: date | None = None) -> int | None:
    if dob is None:
        return None
    today = today or _utcnow().date()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def patient_profile(u: User) -> dict:
    """What clinic staff see about a registered patient (never the password hash or lockout data)."""
    return {"id": u.id, "full_name": u.full_name, "email": u.email, "phone": u.phone or "",
            "date_of_birth": u.date_of_birth.isoformat() if u.date_of_birth else None,
            "age": age_on(u.date_of_birth), "sex": u.sex or "", "status": u.status or APPROVED,
            "registered_at": u.created_at.isoformat() + "Z" if u.created_at else None,
            "approved_by": u.approved_by, "approved_at": u.approved_at.isoformat() + "Z" if u.approved_at else None,
            "rejection_reason": u.rejection_reason}


async def list_patients(status: str, query: str = "") -> list[User]:
    async with await db() as s:
        rows = (await s.execute(select(User).where(User.role == PATIENT, User.status == status)
                                .order_by(User.created_at))).scalars().all()
    q = query.strip().lower()
    if q:
        digits = re.sub(r"\D", "", q)
        rows = [u for u in rows if q in u.full_name.lower() or q in u.email.lower()
                or (len(digits) >= 3 and digits in re.sub(r"\D", "", u.phone or ""))]
    return list(rows)


async def set_patient_status(user_id: int, status: str, actor: "Account", reason: str = "") -> User:
    """Approves or rejects a PENDING patient registration and writes the account audit log.

    Raises LookupError (no such patient) or ValueError (not pending any more).
    """
    async with await db() as s:
        user = await s.get(User, user_id)
        if user is None or user.role != PATIENT:
            raise LookupError("No such patient registration.")
        if user.status != PENDING:
            raise ValueError(f"This registration is already {user.status}.")
        now = _utcnow()
        user.status = status
        user.approved_by = actor.full_name
        user.approved_at = now
        user.rejection_reason = reason if status == REJECTED else None
        s.add(AccountAudit(user_id=user.id, action=status, actor_user_id=actor.id, actor_name=actor.full_name,
                           detail=reason, created_at=now))
        await s.commit()
        logger.info("Registration %s %s by %s", user.id, status, actor.label)
        return user


async def account_audit(user_id: int) -> list[dict]:
    async with await db() as s:
        rows = (await s.execute(select(AccountAudit).where(AccountAudit.user_id == user_id)
                                .order_by(AccountAudit.id))).scalars().all()
    return [{"action": a.action, "by": a.actor_name, "detail": a.detail, "at": a.created_at.isoformat() + "Z"}
            for a in rows]


async def find_patient_id(email: str) -> int | None:
    """The account id of a registered PATIENT with this email, if any."""
    user = await find_user(email) if email else None
    return user.id if user and user.role == PATIENT else None


class LoginLocked(Exception):
    """The email is locked. retry_after: whole seconds until the lock ends (same for every email)."""

    def __init__(self, retry_after: int):
        super().__init__(retry_after)
        self.retry_after = retry_after


def _seconds_left(until: datetime, now: datetime) -> int:
    return max(1, int((until - now).total_seconds() + 0.999))


async def authenticate(email: str, password: str) -> Account | None:
    """Checks a login. Returns the account, None for a wrong email/password, or raises LoginLocked.

    Failures are counted per email, whether or not the account exists, so neither the
    message nor the lockout reveals which emails are registered.
    """
    now = _utcnow()
    async with await db() as s:
        user = (await s.execute(select(User).where(User.email == email))).scalar_one_or_none()
        row = user
        if row is None:
            row = await s.get(LoginAttempt, email)
            if row is None:
                row = LoginAttempt(email=email, failed_attempts=0)
                s.add(row)
        if row.locked_until and row.locked_until > now:
            await asyncio.to_thread(verify_password, password, _DUMMY_HASH)
            raise LoginLocked(_seconds_left(row.locked_until, now))
        ok = await asyncio.to_thread(verify_password, password, user.password_hash if user else _DUMMY_HASH)
        if ok and user is not None:
            user.failed_attempts, user.locked_until = 0, None
            await s.commit()
            return _account(user)
        if row.locked_until and row.locked_until <= now:      # an old lock has run out: start counting again
            row.failed_attempts, row.locked_until = 0, None
        row.failed_attempts = (row.failed_attempts or 0) + 1
        if row.failed_attempts >= MAX_FAILED:
            row.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            row.failed_attempts = 0
            logger.warning("Login locked for %s minutes after %s failed attempts", LOCK_MINUTES, MAX_FAILED)
        await s.commit()
        return None


# ------------------------------------------------------------------ login sessions


def _token_hash(token: str) -> str:
    return hmac.new(SESSION_SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()


async def start_session(account: Account) -> str:
    token = secrets.token_urlsafe(32)
    now = _utcnow()
    async with await db() as s:
        s.add(LoginSession(token_hash=_token_hash(token), user_id=account.id, created_at=now,
                           expires_at=now + timedelta(hours=SESSION_HOURS)))
        await s.commit()
    return token


async def account_for_token(token: str) -> Account | None:
    if not token:
        return None
    async with await db() as s:
        sess = await s.get(LoginSession, _token_hash(token))
        if sess is None:
            return None
        if sess.expires_at <= _utcnow():
            await s.delete(sess)
            await s.commit()
            return None
        user = await s.get(User, sess.user_id)
        return _account(user) if user else None


async def end_session(token: str) -> None:
    if token:
        async with await db() as s:
            await s.execute(delete(LoginSession).where(LoginSession.token_hash == _token_hash(token)))
            await s.commit()


def _is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")


def set_login_cookie(response, request: Request, token: str) -> None:
    response.set_cookie(COOKIE, token, max_age=SESSION_HOURS * 3600, httponly=True,
                        samesite="lax", secure=_is_https(request), path="/")


async def current_account(request: Request) -> Account | None:
    if not hasattr(request.state, "account"):
        request.state.account = await account_for_token(request.cookies.get(COOKIE, ""))
    return request.state.account


# ------------------------------------------------------------------ access control


class LoginRequired(Exception):
    """Raised by page dependencies; main.py turns it into a redirect to the login page."""


class PageForbidden(Exception):
    """Raised by page dependencies for the wrong role; main.py shows a 403 page."""


def _webhook_token_ok(request: Request) -> bool:
    supplied = request.headers.get("x-webhook-token", "")
    return bool(WEBHOOK_TOKEN) and hmac.compare_digest(supplied.encode(), WEBHOOK_TOKEN.encode())


NOT_APPROVED = "Your registration is waiting for the clinic's approval."
REJECTED_MSG = "Your registration was not approved. Please contact the clinic desk."


def require_role(*roles: str, page: bool = False, webhook: bool = False, dev_staff: bool | None = None,
                 allow_unapproved: bool = False):
    """FastAPI dependency: the caller must be logged in with one of `roles`.

    A patient whose registration is pending or rejected gets 403 on every route unless the
    route sets allow_unapproved (only their status page and status API do).

    page:      no login -> redirect to "/" (instead of 401); wrong role -> 403 page.
    webhook:   also accept a machine call with a valid X-Webhook-Token header.
    dev_staff: with DEV_MODE on, any STAFF login may use this route. Defaults to True for
               routes meant for staff. Patients never get extra access.
    """
    allowed = frozenset(roles)
    relax = bool(allowed & STAFF) if dev_staff is None else dev_staff

    async def dependency(request: Request) -> Account:
        if webhook and _webhook_token_ok(request):
            return MACHINE
        account = await current_account(request)
        if account is None:
            if page:
                raise LoginRequired()
            raise HTTPException(401, "Please log in.")
        if account.role in allowed or (relax and DEV_MODE and account.role in STAFF):
            if account.role == PATIENT and not account.approved and not allow_unapproved:
                if page:
                    raise PageForbidden()
                raise HTTPException(403, REJECTED_MSG if account.status == REJECTED else NOT_APPROVED)
            return account
        if page:
            raise PageForbidden()
        raise HTTPException(403, "Your role can't use this.")

    dependency.roles = allowed          # read by the route audit test
    return dependency


def require_dev_staff(page: bool = True):
    """Demo-only routes: 404 unless DEV_MODE is on, then any staff login."""
    staff = require_role(*STAFF, page=page)

    async def dependency(request: Request) -> Account:
        if not DEV_MODE:
            raise HTTPException(404, "Not found")
        return await staff(request)

    dependency.roles = STAFF
    return dependency


class DevOnlyGate:
    """ASGI middleware guarding routes we don't own: ADK's dev UI and agent API, and the API docs.

    They expose every case, so they answer 404 unless DEV_MODE is on, and even then need a
    staff login. It works from a snapshot of those routes, so routes a future ADK version
    adds are covered too. Pure ASGI so the /run_live websocket is covered as well.
    """

    def __init__(self, app, routes, public_paths=("/health",)):
        self.app = app
        self.routes = [r for r in routes if getattr(r, "path", None) not in public_paths]

    def gated(self, scope) -> bool:
        from starlette.routing import Match
        return any(r.matches(scope)[0] != Match.NONE for r in self.routes)

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and self.gated(scope):
            status = 404
            if DEV_MODE:
                cookie = SimpleCookie()
                for name, value in scope.get("headers", []):
                    if name == b"cookie":
                        cookie.load(value.decode("latin-1"))
                token = cookie[COOKIE].value if COOKIE in cookie else ""
                account = await account_for_token(token)
                status = 0 if account and account.role in STAFF else 401 if account is None else 403
            if status:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = {404: "Not found", 401: "Please log in.", 403: "Staff only."}[status]
                await JSONResponse({"detail": body}, status_code=status)(scope, receive, send)
                return
        await self.app(scope, receive, send)


# ------------------------------------------------------------------ routes

router = APIRouter()


def _page(name: str):
    return FileResponse(STATIC_DIR / name, headers={"Cache-Control": "no-store"})


@router.get("/", include_in_schema=False)
async def login_page(request: Request):
    account = await current_account(request)
    if account:
        return RedirectResponse(HOME.get(account.role, "/"), status_code=303)
    return _page("login.html")


@router.get("/register", include_in_schema=False)
async def register_page(request: Request):
    account = await current_account(request)
    if account:
        return RedirectResponse(HOME.get(account.role, "/"), status_code=303)
    return _page("register.html")


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    return body if isinstance(body, dict) else {}


GENERIC_LOGIN_ERROR = "Email or password is incorrect."
LOCKED_ERROR = f"Too many failed attempts. Please try again in {LOCK_MINUTES} minutes."


@router.post("/api/auth/login")
async def login(request: Request):
    errors, email, password = validate_login(await _json_body(request))
    if errors:
        return JSONResponse({"detail": "Please fix the highlighted fields.", "errors": errors}, status_code=422)
    try:
        account = await authenticate(email, password)
    except LoginLocked as locked:
        # Same message and timing for every email, registered or not.
        return JSONResponse({"detail": LOCKED_ERROR, "retry_after_seconds": locked.retry_after},
                            status_code=429, headers={"Retry-After": str(locked.retry_after)})
    if account is None:
        return JSONResponse({"detail": GENERIC_LOGIN_ERROR}, status_code=401)
    response = JSONResponse({"redirect": HOME[account.role], "user": account.public()})
    set_login_cookie(response, request, await start_session(account))
    logger.info("Login: user %s (%s)", account.id, account.role)
    return response


@router.post("/api/auth/register")
async def register(request: Request):
    """Patients only. Staff accounts come from scripts/seed_users.py; any 'role' sent is ignored."""
    errors, clean = validate_registration(await _json_body(request))
    if errors:
        return JSONResponse({"detail": "Please fix the highlighted fields.", "errors": errors}, status_code=422)
    try:
        account = await create_user(clean["email"], clean["password"], clean["full_name"], PATIENT,
                                    phone=clean["phone"], date_of_birth=clean["date_of_birth"], sex=clean["sex"],
                                    status=PENDING)
    except ValueError:
        msg = "This email is already registered. Try logging in instead."
        return JSONResponse({"detail": msg, "errors": {"email": msg}}, status_code=409)
    response = JSONResponse({"redirect": HOME[PATIENT], "user": account.public()})
    set_login_cookie(response, request, await start_session(account))
    return response


@router.get("/api/auth/me")
async def me(request: Request):
    account = await current_account(request)
    if account is None:
        raise HTTPException(401, "Please log in.")
    return account.public()


@router.post("/api/auth/logout")
async def logout(request: Request):
    await end_session(request.cookies.get(COOKIE, ""))
    response = JSONResponse({"redirect": "/"}, headers={"Cache-Control": "no-store", "Clear-Site-Data": '"cache"'})
    response.delete_cookie(COOKIE, path="/")
    return response


PUBLIC_ROUTES = {
    ("/", "GET"), ("/register", "GET"), ("/api/auth/login", "POST"), ("/api/auth/register", "POST"),
    ("/api/auth/me", "GET"), ("/api/auth/logout", "POST"),
}
