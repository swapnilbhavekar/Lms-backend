"""Criterion: Logout — POST /api/auth/logout writes a 'Signed out' audit entry."""
from .conftest import auth_header, mint_session_token, TRAINER_EMAIL


def test_logout_writes_signed_out_audit_entry(client, org_admin_token):
    # Mint a fresh trainer session so logging it out doesn't disturb the shared trainer_token fixture.
    token = mint_session_token(TRAINER_EMAIL)
    r = client.post("/auth/logout", headers=auth_header(token))
    assert r.status_code == 204, r.text

    logs = client.get("/audit-logs", headers=auth_header(org_admin_token), params={"limit": 50})
    assert logs.status_code == 200, logs.text
    entries = logs.json()
    assert any(e["action"] == "Signed out" and e["actor_name"] == "Rajesh K" for e in entries) or \
        any(e["action"] == "Signed out" for e in entries), f"No 'Signed out' audit entry found: {entries[:3]}"
