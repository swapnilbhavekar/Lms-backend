"""Criterion: Server-side RBAC — learner/trainer get 403 on admin-only writes; org admin can't grant
Super Admin or edit system roles; a suspended user's /api/me is 403 (temporarily toggled & restored)."""
import uuid

from .conftest import auth_header


def test_learner_and_trainer_rejected_on_admin_writes(client, learner_token, trainer_token):
    payload = {"name": "TEST_ RBAC", "email": f"tscheck-rbac-{uuid.uuid4().hex[:8]}@example.com",
               "phone": "", "role": "Employee/Student", "department": "QA", "status": "Active"}
    for tok in (learner_token, trainer_token):
        r = client.post("/users", headers=auth_header(tok), json=payload)
        assert r.status_code == 403, r.text

    r2 = client.post("/roles", headers=auth_header(learner_token),
                      json={"name": f"TEST_ Role {uuid.uuid4().hex[:6]}", "description": "x", "permissions": []})
    assert r2.status_code == 403, r2.text

    r3 = client.put("/organizations/current", headers=auth_header(learner_token), json={"name": "Hacked"})
    assert r3.status_code == 403, r3.text

    r4 = client.get("/audit-logs", headers=auth_header(learner_token))
    assert r4.status_code == 403, r4.text


def test_org_admin_cannot_grant_super_admin_or_edit_system_role(client, org_admin_token):
    payload = {"name": "TEST_ Super Attempt", "email": f"tscheck-super-{uuid.uuid4().hex[:8]}@example.com",
               "phone": "", "role": "Super Admin", "department": "QA", "status": "Active"}
    r = client.post("/users", headers=auth_header(org_admin_token), json=payload)
    assert r.status_code == 403, r.text

    r2 = client.put("/roles/role-org", headers=auth_header(org_admin_token), json={"description": "hacked"})
    assert r2.status_code == 403, r2.text


def test_suspended_user_me_is_403(client, org_admin_token, trainer_token):
    # Suspend the seeded trainer, confirm /me is 403, then restore to Active immediately.
    me = client.get("/me", headers=auth_header(trainer_token))
    assert me.status_code == 200, me.text
    trainer_id = me.json()["id"]
    try:
        suspend = client.put(f"/users/{trainer_id}", headers=auth_header(org_admin_token), json={"status": "Suspended"})
        assert suspend.status_code == 200, suspend.text
        blocked = client.get("/me", headers=auth_header(trainer_token))
        assert blocked.status_code == 403, blocked.text
    finally:
        restore = client.put(f"/users/{trainer_id}", headers=auth_header(org_admin_token), json={"status": "Active"})
        assert restore.status_code == 200, restore.text
        confirm = client.get("/me", headers=auth_header(trainer_token))
        assert confirm.status_code == 200 and confirm.json()["status"] == "Active", confirm.text
