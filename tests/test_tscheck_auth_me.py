"""Criterion: Real sign-in with Emergent-managed Clerk; GET /api/me behavior."""
from .conftest import auth_header


def test_me_requires_token(client):
    r = client.get("/me")
    assert r.status_code == 401, r.text


def test_me_with_valid_token_returns_role_org_permissions(client, org_admin_token):
    r = client.get("/me", headers=auth_header(org_admin_token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["role"] == "Organization Admin"
    assert body["org_name"]
    assert isinstance(body["permissions"], list) and "users.manage" in body["permissions"]
