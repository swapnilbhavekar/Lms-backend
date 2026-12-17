"""Criterion: User Management bound to MongoDB — list, create, duplicate-email error, update/deactivate, audit."""
import uuid

from .conftest import auth_header


def _uniq_email():
    return f"tscheck-user-{uuid.uuid4().hex[:8]}@example.com"


def test_users_list_has_seeded_org_default_users(client, org_admin_token):
    r = client.get("/users", headers=auth_header(org_admin_token), params={"size": 200})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] >= 13, f"expected >=13 seeded users, got {body['total']}"


def test_create_user_persists_and_duplicate_email_rejected(client, org_admin_token):
    email = _uniq_email()
    payload = {
        "name": "TEST_ Tscheck User", "email": email, "phone": "+91 90000 00000",
        "role": "Employee/Student", "department": "QA", "status": "Active",
    }
    created = client.post("/users", headers=auth_header(org_admin_token), json=payload)
    assert created.status_code == 201, created.text
    uid = created.json()["id"]

    # Persists after a fresh GET (simulating reload)
    fetched = client.get(f"/users/{uid}", headers=auth_header(org_admin_token))
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["email"] == email.lower()

    # Duplicate email -> error from API
    dup = client.post("/users", headers=auth_header(org_admin_token), json=payload)
    assert dup.status_code == 409, dup.text

    # Edit persists
    upd = client.put(f"/users/{uid}", headers=auth_header(org_admin_token), json={"department": "Engineering"})
    assert upd.status_code == 200, upd.text
    refetch = client.get(f"/users/{uid}", headers=auth_header(org_admin_token))
    assert refetch.json()["department"] == "Engineering"

    # Deactivate persists
    deact = client.put(f"/users/{uid}", headers=auth_header(org_admin_token), json={"status": "Suspended"})
    assert deact.status_code == 200, deact.text
    refetch2 = client.get(f"/users/{uid}", headers=auth_header(org_admin_token))
    assert refetch2.json()["status"] == "Suspended"

    # Activity shows audit entries for this user
    logs = client.get("/audit-logs", headers=auth_header(org_admin_token), params={"limit": 200})
    assert logs.status_code == 200, logs.text
    assert any(e.get("target_id") == uid for e in logs.json()), "No audit entries for created user"
