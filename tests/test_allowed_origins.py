"""ALLOWED_ORIGINS: logging in and registering through a tunnel or deployed URL. Runs offline.

Regression: through a VS Code dev tunnel the browser sends Origin: https://<tunnel>, while
the server listens on 127.0.0.1. ADK's origin check answered every such POST with a
plain-text 403 before our handlers ran, so the pages showed a generic error.
"""

import uuid

import httpx
import pytest

from conftest import TUNNEL_ORIGIN
from server import main

GOOD = {"full_name": "Asha Kumari", "phone": "+91 98765 43210", "date_of_birth": "1990-05-17",
        "sex": "Female", "password": "Str0ng!pass", "confirm_password": "Str0ng!pass"}


def _client(origin: str) -> httpx.AsyncClient:
    # The server is on loopback, as it is behind the dev tunnel.
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                             base_url="http://127.0.0.1:8000", headers={"Origin": origin})


def _email() -> str:
    return f"tunnel.{uuid.uuid4().hex[:10]}@example.com"


async def test_register_from_allowed_tunnel_origin_reaches_our_handler():
    async with _client(TUNNEL_ORIGIN) as c:
        r = await c.post("/api/auth/register", json={**GOOD, "email": _email()})
    assert r.status_code == 200, r.text
    assert r.json()["redirect"] == "/patient"


async def test_login_from_allowed_tunnel_origin_reaches_our_handler():
    async with _client(TUNNEL_ORIGIN) as c:
        r = await c.post("/api/auth/login", json={"email": _email(), "password": "Wr0ng!pass"})
    # 401 with our JSON message means the login handler ran; ADK's block is a plain-text 403.
    assert r.status_code == 401, r.text
    assert r.json()["detail"] == "Email or password is incorrect."


@pytest.mark.parametrize("path, body", [
    ("/api/auth/login", {"email": "someone@example.com", "password": "Wr0ng!pass"}),
    ("/api/auth/register", {**GOOD, "email": "blocked@example.com"}),
])
async def test_post_from_other_origin_is_still_blocked(path, body):
    async with _client("https://evil.example") as c:
        r = await c.post(path, json=body)
    assert r.status_code == 403
    assert "origin not allowed" in r.text


@pytest.mark.parametrize("raw, expected", [
    ("", []),
    (" , ,", []),
    ("https://a.example/", ["https://a.example"]),
    (" https://a.example , https://b.example:8443// ", ["https://a.example", "https://b.example:8443"]),
    ("*", []),
    ("https://a.example,*", ["https://a.example"]),
    ("regex:.*", []),
])
def test_parse_allowed_origins(raw, expected):
    assert main.parse_allowed_origins(raw) == expected


def test_app_uses_the_parsed_setting():
    assert main.ALLOWED_ORIGINS == [TUNNEL_ORIGIN]


# What a VS Code dev tunnel actually forwards for a POST from its own page: Origin and Host
# rewritten to the loopback address, the real address only in X-Forwarded-*.
TUNNEL_HEADERS = {"Host": "localhost:8000", "Origin": "http://localhost:8000",
                  "X-Forwarded-Proto": "https", "X-Forwarded-Host": TUNNEL_ORIGIN.split("://", 1)[1]}


def _via_tunnel(**override) -> httpx.AsyncClient:
    headers = {k: v for k, v in {**TUNNEL_HEADERS, **override}.items() if v is not None}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                             base_url="http://127.0.0.1:8000", headers=headers)


async def test_login_and_register_through_tunnel_rewrite_reach_our_handlers():
    async with _via_tunnel() as c:
        login = await c.post("/api/auth/login", json={"email": _email(), "password": "Wr0ng!pass"})
        register = await c.post("/api/auth/register", json={**GOOD, "email": _email()})
    assert login.status_code == 401, login.text
    assert login.json()["detail"] == "Email or password is incorrect."
    assert register.status_code == 200, register.text
    # Through the tunnel the site is https, so the login cookie must be Secure.
    assert "secure" in register.headers["set-cookie"].lower()


@pytest.mark.parametrize("override", [
    {"X-Forwarded-Host": "other-tunnel.example"},      # a tunnel address that isn't allowed
    {"X-Forwarded-Proto": "http"},                     # not the allowed https address
    {"Origin": "https://evil.example"},                # a real other site, forwarded
])
async def test_tunnel_rewrite_is_only_trusted_for_allowed_addresses(override):
    async with _via_tunnel(**override) as c:
        r = await c.post("/api/auth/login", json={"email": _email(), "password": "Wr0ng!pass"})
    assert r.status_code == 403, r.text


async def test_without_allowed_origins_the_rewrite_is_not_trusted():
    blocked = []

    async def app(scope, receive, send):
        blocked.append(dict(scope["headers"])[b"origin"])

    mw = main.RestoreForwardedOrigin(app, allowed_origins=[])
    headers = [(k.lower().encode(), v.encode()) for k, v in TUNNEL_HEADERS.items()]
    await mw({"type": "http", "headers": headers}, None, None)
    assert blocked == [b"http://localhost:8000"]
