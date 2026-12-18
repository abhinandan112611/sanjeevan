"""DEMO ACCOUNTS ONLY, never use on a real deployment.

Creates the fake staff accounts (doctors, clinic staff, lab staff) the demo uses. Staff
accounts can't be created through the app: registration always makes a patient. The
passwords below are public in this repository, so anyone could log in with them.

Idempotent: accounts that already exist are skipped (their passwords are not changed).
Uses the same database as the app (SESSION_DB_URI in .env, or SQLite data/sessions.db).

    .venv\\Scripts\\python.exe scripts\\seed_users.py
"""

import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from server import auth  # noqa: E402

# (full name, email, password, role, phone) -- all fake.
DEMO_ACCOUNTS = [
    ("Dr. Ananya Rao", "ananya.rao@carepathway.test", "Doctor@1001", auth.DOCTOR, "+919810000101"),
    ("Dr. Vikram Mehta", "vikram.mehta@carepathway.test", "Doctor@1002", auth.DOCTOR, "+919810000102"),
    ("Dr. Priya Nair", "priya.nair@carepathway.test", "Doctor@1003", auth.DOCTOR, "+919810000103"),
    ("Dr. Arjun Iyer", "arjun.iyer@carepathway.test", "Doctor@1004", auth.DOCTOR, "+919810000104"),
    ("Dr. Fatima Shaikh", "fatima.shaikh@carepathway.test", "Doctor@1005", auth.DOCTOR, "+919810000105"),
    ("Rohan Das", "rohan.das@carepathway.test", "Clinic@2001", auth.CLINIC, "+919820000201"),
    ("Meera Pillai", "meera.pillai@carepathway.test", "Clinic@2002", auth.CLINIC, "+919820000202"),
    ("Sanjay Kulkarni", "sanjay.kulkarni@carepathway.test", "Clinic@2003", auth.CLINIC, "+919820000203"),
    ("Kavya Reddy", "kavya.reddy@carepathway.test", "Clinic@2004", auth.CLINIC, "+919820000204"),
    ("Imran Khan", "imran.khan@carepathway.test", "Clinic@2005", auth.CLINIC, "+919820000205"),
    ("Neha Joshi", "neha.joshi@carepathway.test", "Lab@3001", auth.LAB, "+919830000301"),
    ("Rahul Verma", "rahul.verma@carepathway.test", "Lab@3002", auth.LAB, "+919830000302"),
    ("Sneha Patil", "sneha.patil@carepathway.test", "Lab@3003", auth.LAB, "+919830000303"),
    ("Aditya Bose", "aditya.bose@carepathway.test", "Lab@3004", auth.LAB, "+919830000304"),
    ("Lakshmi Menon", "lakshmi.menon@carepathway.test", "Lab@3005", auth.LAB, "+919830000305"),
]


def _db_uri() -> str:
    uri = os.getenv("SESSION_DB_URI", f"sqlite+aiosqlite:///{(ROOT / 'data' / 'sessions.db').as_posix()}")
    for prefix in ("postgresql://", "postgres://"):
        if uri.startswith(prefix):
            uri = "postgresql+asyncpg://" + uri[len(prefix):]
    return uri


async def seed(accounts=DEMO_ACCOUNTS) -> list[tuple[str, str, str, str]]:
    """Creates any missing accounts. Returns (email, role, name, 'created'|'already there') rows."""
    rows = []
    for name, email, password, role, phone in accounts:
        if await auth.find_user(email):
            rows.append((email, role, name, "already there"))
            continue
        try:
            await auth.create_user(email, password, name, role, phone=phone)
            rows.append((email, role, name, "created"))
        except ValueError:                      # created by someone else in the meantime
            rows.append((email, role, name, "already there"))
    return rows


async def main():
    uri = _db_uri()
    (ROOT / "data").mkdir(exist_ok=True)
    kwargs = ({"connect_args": {"statement_cache_size": 0}, "pool_size": 3, "max_overflow": 2}
              if uri.startswith("postgresql") else {})
    auth.configure(uri, kwargs)
    rows = await seed()
    print("DEMO ACCOUNTS ONLY, never use on a real deployment.\n")
    print(f"{'email':36} {'role':14} {'name':22} status")
    print("-" * 90)
    for email, role, name, status in rows:
        print(f"{email:36} {role:14} {name:22} {status}")
    print("-" * 90)
    print(f"{sum(r[3] == 'created' for r in rows)} created, {sum(r[3] != 'created' for r in rows)} already there. "
          "Passwords are not shown.")


if __name__ == "__main__":
    asyncio.run(main())
