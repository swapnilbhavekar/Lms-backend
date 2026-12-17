"""Criterion: Organization settings + institutes persisted on server — GET/PUT current org,
institute add/edit/activate-deactivate/assign courses persist via /api/institutes."""
import uuid

from .conftest import auth_header


def test_org_settings_get_and_put_persists(client, org_admin_token):
    r = client.get("/organizations/current", headers=auth_header(org_admin_token))
    assert r.status_code == 200, r.text
    assert r.json()["id"] == "org-default"

    marker = f"TEST_ marker {uuid.uuid4().hex[:6]}"
    settings = r.json().get("settings") or {}
    profile = dict(settings.get("profile") or {})
    original_description = profile.get("description", "")
    profile["description"] = marker
    upd = client.put("/organizations/current", headers=auth_header(org_admin_token),
                      json={"settings": {**settings, "profile": profile}})
    assert upd.status_code == 200, upd.text

    reread = client.get("/organizations/current", headers=auth_header(org_admin_token))
    assert reread.json()["settings"]["profile"]["description"] == marker

    # restore
    profile["description"] = original_description
    client.put("/organizations/current", headers=auth_header(org_admin_token),
                json={"settings": {**settings, "profile": profile}})


def test_institute_crud_persists(client, org_admin_token):
    suffix = uuid.uuid4().hex[:8]
    courses = client.get("/courses", headers=auth_header(org_admin_token))
    assert courses.status_code == 200, courses.text
    course_list = courses.json()
    assert course_list, "no courses to assign"
    course_id = course_list[0]["id"]

    payload = {
        "name": f"TEST_ Institute {suffix}", "code": f"TS{suffix[:8].upper()}", "status": "Active",
        "adminUserIds": [], "learnerIds": [], "courses": [{"courseId": course_id, "visible": True}],
        "config": {},
    }
    created = client.post("/institutes", headers=auth_header(org_admin_token), json=payload)
    assert created.status_code == 201, created.text
    inst_id = created.json()["id"]

    listed = client.get("/institutes", headers=auth_header(org_admin_token))
    assert listed.status_code == 200
    assert any(i["id"] == inst_id for i in listed.json())

    deactivate = client.put(f"/institutes/{inst_id}", headers=auth_header(org_admin_token),
                             json={**payload, "status": "Inactive"})
    assert deactivate.status_code == 200, deactivate.text
    reread = client.get("/institutes", headers=auth_header(org_admin_token))
    inst = next(i for i in reread.json() if i["id"] == inst_id)
    assert inst["status"] == "Inactive"


def test_trainer_forbidden_on_institutes(client, trainer_token):
    r = client.post("/institutes", headers=auth_header(trainer_token), json={
        "name": "TEST_ Trainer Attempt", "code": "TSCHECKTRN", "status": "Active",
        "adminUserIds": [], "learnerIds": [], "courses": [], "config": {},
    })
    assert r.status_code == 403, r.text
