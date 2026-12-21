import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "agents"))
sys.path.insert(0, str(ROOT / "tests"))

# Offline tests: use the scripted model and a throwaway database (cases AND users).
os.environ["CARE_AGENT_MODEL"] = "scripted-model"
os.environ.setdefault("SESSION_DB_URI", f"sqlite+aiosqlite:///{(ROOT / 'data' / 'test_sessions.db').as_posix()}")
if os.environ["SESSION_DB_URI"].startswith("sqlite"):
    _db = Path(os.environ["SESSION_DB_URI"].split("///", 1)[1])
    _db.parent.mkdir(parents=True, exist_ok=True)
    if _db.exists():
        _db.unlink()
# Fixed settings, whatever the developer's .env says: roles are strict unless a test turns
# DEV_MODE on, and machine webhook calls use a known token.
os.environ["DEV_MODE"] = "false"
os.environ["WEBHOOK_TOKEN"] = "test-webhook-token"
os.environ["SESSION_SECRET"] = "test-session-secret"
# A made-up tunnel address (trailing slash and empty entry on purpose: both must be ignored).
TUNNEL_ORIGIN = "https://allowed-tunnel.example"
os.environ["ALLOWED_ORIGINS"] = f" {TUNNEL_ORIGIN}/ ,,"

import scripted_llm  # noqa: E402,F401  (registers the scripted model)

WEBHOOK_TOKEN = os.environ["WEBHOOK_TOKEN"]

# Test accounts, one per role (made-up people; created in the throwaway database only).
TEST_USERS = {
    "doctor": ("test.doctor@carepathway.test", "Doctor@9001", "Dr. Test Doctor", "doctor"),
    "clinic": ("test.clinic@carepathway.test", "Clinic@9002", "Test Clinic", "clinic_staff"),
    "lab": ("test.lab@carepathway.test", "Lab@9003!", "Test Lab", "lab_staff"),
    "patient": ("test.patient@example.com", "Patient@9004", "Test Patient", "patient"),
}


class Clients:
    """One logged-in HTTP client per role, plus a machine client (webhook token) and an anonymous one."""

    def __init__(self, transport, cookies: dict):
        import httpx
        mk = lambda **kw: httpx.AsyncClient(transport=transport, base_url="http://test", **kw)  # noqa: E731
        self.clinic = mk(cookies=cookies["clinic"])
        self.doctor = mk(cookies=cookies["doctor"])
        self.lab = mk(cookies=cookies["lab"])
        self.patient = mk(cookies=cookies["patient"])
        self.machine = mk(headers={"X-Webhook-Token": WEBHOOK_TOKEN})
        self.anon = mk()
        self._all = [self.clinic, self.doctor, self.lab, self.patient, self.machine, self.anon]

    def role(self, name):
        return getattr(self, name)

    async def aclose(self):
        for c in self._all:
            await c.aclose()


@pytest.fixture(scope="session")
async def role_cookies():
    """Creates the test accounts once and logs each one in. Returns their session cookies."""
    import httpx
    from server import auth, main

    cookies = {}
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for key, (email, password, name, role) in TEST_USERS.items():
            if await auth.find_user(email) is None:
                await auth.create_user(email, password, name, role, phone="+919000000000")
            r = await c.post("/api/auth/login", json={"email": email, "password": password})
            assert r.status_code == 200, r.text
            cookies[key] = {auth.COOKIE: r.cookies[auth.COOKIE]}
    return cookies


@pytest.fixture
async def client(role_cookies):
    """Logged-in clients per role: client.clinic, .doctor, .lab, .patient, .machine, .anon."""
    import httpx
    from scripted_llm import MODE
    from server import main

    MODE["misbehave"] = False
    MODE["parallel"] = False
    clients = Clients(httpx.ASGITransport(app=main.app), role_cookies)
    yield clients
    await clients.aclose()
