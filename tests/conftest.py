"""Pre-scaffolded pytest fixtures for the FastAPI backend.

Tests hit the live uvicorn process managed by supervisor (not an in-process ASGI app), so
the app under test is the same one the frontend and Playwright see. Do NOT re-create this
file — add app-specific fixtures below the marker at the bottom.
"""

import os
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

# Load backend/.env directly (CLERK_SECRET_KEY etc.) since tests run standalone, not via uvicorn's loader.
_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
if _ENV_PATH.exists():
    for _line in _ENV_PATH.read_text().splitlines():
        _line = _line.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        _k, _v = _line.split("=", 1)
        os.environ.setdefault(_k.strip(), _v.strip().strip('"'))

BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8001")
API_URL = f"{BACKEND_URL}/api"


def api_url(path: str = "") -> str:
    """Absolute URL for an /api route: api_url("/status") -> http://localhost:8001/api/status."""
    return f"{API_URL}{path}"


@pytest.fixture(scope="session")
def backend_url() -> str:
    return BACKEND_URL


@pytest.fixture
def client():
    """Sync httpx client rooted at /api — the default for endpoint tests.

    Example:
        def test_status(client):
            assert client.get("/status").status_code == 200
    """
    with httpx.Client(base_url=API_URL, timeout=30.0) as c:
        yield c


@pytest_asyncio.fixture
async def aclient():
    """Async variant, for tests that also await motor/backend helpers directly."""
    async with httpx.AsyncClient(base_url=API_URL, timeout=30.0) as c:
        yield c


# --- app-specific fixtures below this line ---
import functools

CLERK_SECRET_KEY = os.environ.get("CLERK_SECRET_KEY", "")
CLERK_API = "https://api.clerk.com/v1"

ADMIN_EMAIL = "admin@creativewebo.edu"
ORG_ADMIN_EMAIL = "meera.joshi@creativewebo.edu"
TRAINER_EMAIL = "rajesh.k@creativewebo.edu"
LEARNER_EMAIL = "aarav.sharma@creativewebo.edu"


@functools.lru_cache(maxsize=16)
def _clerk_user_id(email: str) -> str:
    r = httpx.get(f"{CLERK_API}/users", params={"email_address": email},
                  headers={"Authorization": f"Bearer {CLERK_SECRET_KEY}"}, timeout=15)
    r.raise_for_status()
    data = r.json()
    assert data, f"No Clerk user for {email}"
    return data[0]["id"]


def mint_session_token(email: str) -> str:
    """Mint a fresh Clerk session JWT for a seeded test email (bot-protection bypass for tests)."""
    user_id = _clerk_user_id(email)
    headers = {"Authorization": f"Bearer {CLERK_SECRET_KEY}", "Content-Type": "application/json"}
    s = httpx.post(f"{CLERK_API}/sessions", json={"user_id": user_id}, headers=headers, timeout=15)
    s.raise_for_status()
    sid = s.json()["id"]
    t = httpx.post(f"{CLERK_API}/sessions/{sid}/tokens", json={}, headers=headers, timeout=15)
    t.raise_for_status()
    return t.json()["jwt"]


@pytest.fixture(scope="session")
def admin_token():
    return mint_session_token(ADMIN_EMAIL)


@pytest.fixture(scope="session")
def org_admin_token():
    return mint_session_token(ORG_ADMIN_EMAIL)


@pytest.fixture(scope="session")
def trainer_token():
    return mint_session_token(TRAINER_EMAIL)


@pytest.fixture(scope="session")
def learner_token():
    return mint_session_token(LEARNER_EMAIL)


def auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}

