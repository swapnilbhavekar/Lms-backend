"""Criterion: Organization isolation — a user in another org can't read/update org-default data
and can't create users with a forged org_id."""
import uuid

from .conftest import auth_header


def test_cross_org_isolation(client, admin_token, org_admin_token):
    suffix = uuid.uuid4().hex[:8]
    org_name = f"TEST_ Isolation Org {suffix}"
    org = client.post("/organizations", headers=auth_header(admin_token),
                       json={"name": org_name, "type": "Corporate"})
    assert org.status_code == 201, org.text
    org_id = org.json()["id"]

    other_email = f"tscheck-other-org-{suffix}@example.com"
    other_user = client.post("/users", headers=auth_header(admin_token), json={
        "name": "TEST_ Other Org Admin", "email": other_email, "phone": "", "role": "Organization Admin",
        "department": "Admin", "status": "Active", "org_id": org_id,
    })
    assert other_user.status_code == 201, other_user.text
    other_user_id = other_user.json()["id"]

    # org-default has at least one seeded user (usr-01); try reading it as the other org's token.
    # We can't mint a Clerk token for a non-seeded email, so instead verify org-default admin cannot
    # read/update the new org's user (symmetric isolation check) and that forged org_id is rejected
    # for a non-Super-Admin caller.
    leak = client.get(f"/users/{other_user_id}", headers=auth_header(org_admin_token))
    assert leak.status_code == 404, leak.text

    leak_update = client.put(f"/users/{other_user_id}", headers=auth_header(org_admin_token), json={"department": "Hacked"})
    assert leak_update.status_code == 404, leak_update.text

    leak_institutes = client.get("/institutes", headers=auth_header(org_admin_token))
    assert leak_institutes.status_code in (200, 403)
    if leak_institutes.status_code == 200:
        assert all(i.get("org_id", "org-default") != org_id for i in leak_institutes.json())

    forge = client.post("/users", headers=auth_header(org_admin_token), json={
        "name": "TEST_ Forged Org", "email": f"tscheck-forge-{suffix}@example.com", "phone": "",
        "role": "Employee/Student", "department": "QA", "status": "Active", "org_id": org_id,
    })
    assert forge.status_code == 403, forge.text
