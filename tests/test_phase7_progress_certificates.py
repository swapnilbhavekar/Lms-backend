"""Phase 7A (lesson progress) + Phase 7B (certificates) end-to-end API checks against the live backend.

Seeds its own TEST_ courses/enrollments directly in Mongo (org-default), exercises the real API with minted Clerk
sessions (org admin usr-01, trainer usr-02, learner usr-04) and removes everything it created afterwards.
"""
import os
import re
import time
from datetime import date, timedelta

import httpx
import pytest
from pymongo import MongoClient

from tests.conftest import api_url, auth_header

ORG = "org-default"
LEARNER, TRAINER = "usr-04", "usr-02"
C1, C2 = "TEST_crs_p7_a", "TEST_crs_p7_b"  # C1: legacy curriculum (3 lessons); C2: content tree with prerequisite + future lesson
TODAY = date.today()


@pytest.fixture(scope="module")
def mdb():
    client = MongoClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    ids = [C1, C2]
    clean = lambda: [  # noqa: E731
        db.courses.delete_many({"id": {"$in": ids}}), db.course_content.delete_many({"courseId": {"$in": ids}}),
        db.enrollments.delete_many({"targetId": {"$in": ids}}), db.lesson_progress.delete_many({"courseId": {"$in": ids}}),
        db.certificates.delete_many({"targetId": {"$in": ids}}), db.cert_rules.delete_many({"courseId": {"$in": ids}}),
        db.cert_templates.delete_many({"org_id": ORG, "name": {"$regex": "^TEST_"}}), db.exams.delete_many({"courseId": {"$in": ids}}),
        db.live_sessions.delete_many({"courseId": {"$in": ids}}),
    ]
    clean()
    # Full course shape (copied from a real course) so other suites' course listings stay valid while these exist.
    template = db.courses.find_one({"org_id": ORG, "deleted": {"$ne": True}, "id": {"$not": {"$regex": "^TEST_"}}}, {"_id": 0}) or {}
    base = {**template, "org_id": ORG, "status": "Published", "instructor": "TEST Nobody", "deleted": False}
    db.courses.insert_many([
        {**base, "id": C1, "name": "TEST_ Phase7 Legacy", "trainerIds": [TRAINER],
         "curriculum": [{"id": "tm1", "title": "M1", "lessons": [{"id": "t1-l1", "title": "L1", "type": "Video", "duration": "5 min"}, {"id": "t1-l2", "title": "L2", "type": "Reading", "duration": "5 min"}, {"id": "t1-l3", "title": "L3", "type": "Quiz", "duration": "5 min"}]}]},
        {**base, "id": C2, "name": "TEST_ Phase7 Tree", "trainerIds": [], "curriculum": []},
    ])
    lesson = lambda i, **k: {"id": i, "title": i, "visibility": "Visible", "publish": "Published", "prerequisiteIds": [], "resources": [], **k}  # noqa: E731
    db.course_content.insert_one({"org_id": ORG, "courseId": C2, "modules": [{"id": "t2-m1", "title": "M", "visibility": "Visible", "publish": "Published", "chapters": [
        {"id": "t2-c1", "title": "C", "lessons": [lesson("t2-a"), lesson("t2-b", prerequisiteIds=["t2-a"]), lesson("t2-future", publish="Scheduled", publishAt="2099-01-01T00:00"),
                                                   lesson("t2-hidden", visibility="Hidden")]}]}]})
    for cid in ids:
        db.enrollments.insert_one({"org_id": ORG, "id": f"TEST_enr_{cid}", "userId": LEARNER, "targetType": "course", "targetId": cid, "state": "Approved", "progress": 0, "history": []})
    yield db
    clean()
    client.close()


def trainer_ready(mdb):
    """test_tscheck_rbac briefly suspends the trainer (usr-02) in the parallel run — wait until it's Active again."""
    for _ in range(30):
        if (mdb.users.find_one({"id": TRAINER}, {"status": 1}) or {}).get("status") == "Active":
            return
        time.sleep(0.5)


def call(method, path, token, **kw):
    return httpx.request(method, api_url(path), headers=auth_header(token) if token else {}, timeout=30, **kw)


# ---------------------------------------------------------------- Phase 7A
def test_progress_mark_unmark_and_percent(mdb, learner_token):
    r = call("GET", f"/progress/courses/{C1}", learner_token)
    assert r.status_code == 200, r.text
    assert r.json()["totalLessons"] == 3 and r.json()["percent"] == 0
    r = call("PUT", f"/progress/courses/{C1}/lessons/t1-l1", learner_token, json={"completed": True})
    assert r.status_code == 200 and r.json()["completedLessons"] == 1 and r.json()["percent"] == 33, r.text  # one lesson ≠ whole course
    assert mdb.enrollments.find_one({"targetId": C1, "userId": LEARNER})["progress"] == 33
    assert call("PUT", f"/progress/courses/{C1}/lessons/t1-l1", learner_token, json={"completed": True}).status_code == 200  # idempotent
    assert mdb.lesson_progress.count_documents({"courseId": C1, "lessonId": "t1-l1"}) == 1  # no duplicates
    r = call("PUT", f"/progress/courses/{C1}/lessons/t1-l1", learner_token, json={"completed": False})
    assert r.json()["percent"] == 0 and mdb.lesson_progress.count_documents({"courseId": C1, "lessonId": "t1-l1"}) == 1
    for lid in ("t1-l1", "t1-l2", "t1-l3"):
        r = call("PUT", f"/progress/courses/{C1}/lessons/{lid}", learner_token, json={"completed": True})
    assert r.json()["percent"] == 100 and mdb.enrollments.find_one({"targetId": C1, "userId": LEARNER})["progress"] == 100
    assert mdb.enrollments.find_one({"targetId": C1, "userId": LEARNER})["state"] == "Approved"  # state never auto-changed
    # persistence: a fresh read (new request, as after refresh/re-login) returns the same data
    again = call("GET", f"/progress/courses/{C1}", learner_token).json()
    assert again["completedLessons"] == 3 and all(l["completed"] for l in again["lessons"])
    assert any(p["courseId"] == C1 and p["percent"] == 100 for p in call("GET", "/progress/me", learner_token).json())


def test_progress_tree_prerequisites_and_visibility(mdb, learner_token):
    r = call("GET", f"/progress/courses/{C2}", learner_token).json()
    assert [l["lessonId"] for l in r["lessons"]] == ["t2-a", "t2-b"]  # future-scheduled + hidden lessons excluded
    assert call("PUT", f"/progress/courses/{C2}/lessons/t2-b", learner_token, json={"completed": True}).status_code == 409  # prerequisite
    assert call("PUT", f"/progress/courses/{C2}/lessons/t2-future", learner_token, json={"completed": True}).status_code == 404
    assert call("PUT", f"/progress/courses/{C2}/lessons/t2-a", learner_token, json={"completed": True}).json()["percent"] == 50
    assert call("PUT", f"/progress/courses/{C2}/lessons/t2-b", learner_token, json={"completed": True}).json()["percent"] == 100


def test_progress_import_fills_only_missing(mdb, learner_token):
    call("PUT", f"/progress/courses/{C2}/lessons/t2-b", learner_token, json={"completed": False})  # explicit "incomplete" record
    mdb.lesson_progress.delete_one({"courseId": C2, "lessonId": "t2-a"})  # never recorded on the server
    r = call("POST", "/progress/import", learner_token, json={"lessonIds": ["t2-a", "t2-b", "not-a-lesson"]})
    assert r.status_code == 200 and r.json()["imported"] == 1, r.text
    assert mdb.lesson_progress.find_one({"courseId": C2, "lessonId": "t2-b"})["completed"] is False  # not overwritten
    assert call("POST", "/progress/import", learner_token, json={"lessonIds": ["t2-a"]}).json()["imported"] == 0  # repeat is safe
    call("PUT", f"/progress/courses/{C2}/lessons/t2-b", learner_token, json={"completed": True})


def test_progress_role_access(mdb, learner_token, trainer_token, org_admin_token):
    assert call("GET", f"/progress/courses/{C1}?user_id=usr-01", learner_token).status_code == 403
    assert call("GET", f"/progress/courses/{C1}/learners", learner_token).status_code == 403
    assert call("PUT", f"/progress/courses/{C1}/lessons/t1-l1", trainer_token, json={"completed": True}).status_code == 403
    trainer_ready(mdb)
    rows = call("GET", f"/progress/courses/{C1}/learners", trainer_token)  # assigned trainer
    assert rows.status_code == 200 and any(x["userId"] == LEARNER and x["percent"] == 100 for x in rows.json())
    assert call("GET", f"/progress/courses/{C2}/learners", trainer_token).status_code == 403  # not assigned
    admin = call("GET", f"/progress/courses/{C2}/learners", org_admin_token)
    assert admin.status_code == 200 and admin.json()[0]["percent"] == 100
    assert call("GET", f"/progress/courses/{C1}?user_id={LEARNER}", org_admin_token).json()["percent"] == 100
    assert call("GET", f"/progress/courses/{C1}", None).status_code == 401


# ---------------------------------------------------------------- Phase 7B
def _eligible(token, cid):
    return [e for e in call("GET", "/certificates/eligible", token).json() if e["targetId"] == cid]


def test_templates_crud_and_access(mdb, org_admin_token, trainer_token):
    body = {"name": "TEST_ tpl", "layout": "Modern", "orgName": "TEST Org", "primary": "#111111", "accent": "#222222", "title": "T",
            "body": "{{learner_name}} completed {{course_name}}", "signatory": "S", "signatoryTitle": "ST"}
    trainer_ready(mdb)
    assert call("POST", "/certificates/templates", trainer_token, json=body).status_code == 403
    assert call("POST", "/certificates/templates", org_admin_token, json={**body, "body": "no placeholders"}).status_code == 422
    r = call("POST", "/certificates/templates", org_admin_token, json=body)
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    assert call("POST", "/certificates/templates", org_admin_token, json=body).status_code == 409  # duplicate name
    assert call("PUT", f"/certificates/templates/{tid}", org_admin_token, json={**body, "title": "T2"}).json()["title"] == "T2"
    assert any(t["id"] == tid and t["title"] == "T2" for t in call("GET", "/certificates/templates", org_admin_token).json())
    assert call("DELETE", f"/certificates/templates/{tid}", org_admin_token).status_code == 204
    assert all(t["id"] != tid for t in call("GET", "/certificates/templates", org_admin_token).json())


def test_rules_and_eligibility(mdb, org_admin_token, trainer_token, learner_token):
    rule = {"enabled": True, "requireAttendance": False, "requireExams": False, "templateId": "tpl-classic", "validityMonths": 12, "allowReissue": False}
    trainer_ready(mdb)
    assert call("PUT", f"/certificates/rules/{C2}", trainer_token, json=rule).status_code == 403  # trainer not assigned to C2
    trainer_ready(mdb)
    assert call("PUT", f"/certificates/rules/{C1}", trainer_token, json=rule).status_code == 200
    assert call("GET", "/certificates/rules", org_admin_token).json()[C1]["validityMonths"] == 12
    assert _eligible(org_admin_token, C1) and _eligible(org_admin_token, C1)[0]["userId"] == LEARNER  # 100% lessons, no extra requirements
    assert call("GET", "/certificates/eligible", learner_token).json() == []
    # attendance enforced only when enabled
    mdb.live_sessions.insert_one({"org_id": ORG, "id": "TEST_ls", "courseId": C1, "status": "Completed", "deleted": False, "participants": [{"userId": LEARNER, "attendance": "Absent"}]})
    assert _eligible(org_admin_token, C1)
    call("PUT", f"/certificates/rules/{C1}", org_admin_token, json={**rule, "requireAttendance": True})
    assert not _eligible(org_admin_token, C1)
    mdb.live_sessions.update_one({"id": "TEST_ls"}, {"$set": {"participants.0.attendance": "Present"}})
    assert _eligible(org_admin_token, C1)
    # exams enforced only when enabled
    mdb.exams.insert_one({"org_id": ORG, "id": "TEST_ex", "courseId": C1, "status": "Published", "deleted": False, "resultsPublished": False, "passMarks": 1, "questions": []})
    assert _eligible(org_admin_token, C1)
    call("PUT", f"/certificates/rules/{C1}", org_admin_token, json={**rule, "requireAttendance": True, "requireExams": True})
    assert not _eligible(org_admin_token, C1)
    call("PUT", f"/certificates/rules/{C1}", org_admin_token, json=rule)
    # one lesson incomplete → not eligible
    call("PUT", f"/progress/courses/{C1}/lessons/t1-l3", learner_token, json={"completed": False})
    assert not _eligible(org_admin_token, C1)
    call("PUT", f"/progress/courses/{C1}/lessons/t1-l3", learner_token, json={"completed": True})


def test_issue_verify_renew_revoke_expiry(mdb, org_admin_token, trainer_token, learner_token):
    rule = {"enabled": True, "requireAttendance": False, "requireExams": False, "templateId": "tpl-classic", "validityMonths": 12, "allowReissue": False}
    call("PUT", f"/certificates/rules/{C1}", org_admin_token, json=rule)
    issue = {"courseId": C1, "userId": LEARNER, "templateId": "tpl-classic", "issuedAt": TODAY.isoformat()}
    assert call("POST", "/certificates", learner_token, json=issue).status_code == 403
    trainer_ready(mdb)
    assert call("POST", "/certificates", trainer_token, json={**issue, "courseId": C2}).status_code == 403
    assert call("GET", "/certificates", learner_token).status_code == 200 and not [c for c in call("GET", "/certificates", learner_token).json() if c["targetId"] == C1]  # nothing before issuance
    r = call("POST", "/certificates", trainer_token, json=issue)  # assigned trainer may issue
    assert r.status_code == 201, r.text
    cert = r.json()
    assert re.fullmatch(r"CW-\d{4}-\d{5,6}", cert["certId"]) and cert["template"]["id"] == "tpl-classic" and cert["expiresAt"]  # validity applied
    assert call("POST", "/certificates", org_admin_token, json=issue).status_code == 409  # already holds one, re-issue off
    mine = [c for c in call("GET", "/certificates", learner_token).json() if c["targetId"] == C1]
    assert len(mine) == 1 and mine[0]["certId"] == cert["certId"]  # appears in the learner portal data
    v = call("GET", f"/certificates/verify/{cert['certId'].lower()}", None)  # public, case-insensitive
    assert v.status_code == 200 and v.json()["status"] == "Active" and v.json()["learnerName"]
    assert call("GET", "/certificates/verify/CW-0000-00000", None).status_code == 404
    new_exp = (TODAY + timedelta(days=800)).isoformat()
    assert call("POST", f"/certificates/{cert['id']}/renew", learner_token, json={"expiresAt": new_exp}).status_code in (403, 404)
    assert call("POST", f"/certificates/{cert['id']}/renew", org_admin_token, json={"expiresAt": "2000-01-01"}).status_code == 422
    assert call("POST", f"/certificates/{cert['id']}/renew", org_admin_token, json={"expiresAt": new_exp}).json()["expiresAt"] == new_exp
    assert call("POST", f"/certificates/{cert['id']}/remind", org_admin_token).status_code == 200
    r = call("POST", f"/certificates/{cert['id']}/revoke", org_admin_token, json={"reason": "TEST revoke"})
    assert r.status_code == 200 and r.json()["revoked"]
    assert [h["action"] for h in r.json()["history"]] == ["Issued", "Renewed", "Renewal reminder", "Revoked"]
    assert call("GET", f"/certificates/verify/{cert['certId']}", None).json()["status"] == "Revoked"
    assert call("POST", f"/certificates/{cert['id']}/renew", org_admin_token, json={"expiresAt": new_exp}).status_code == 409
    assert call("POST", f"/certificates/{cert['id']}/revoke", org_admin_token, json={"reason": "again"}).status_code == 409
    # revoked → may issue again; expired certificate verifies as Expired
    r2 = call("POST", "/certificates", org_admin_token, json={**issue, "issuedAt": (TODAY - timedelta(days=30)).isoformat(), "expiresAt": (TODAY - timedelta(days=1)).isoformat()})
    assert r2.status_code == 201, r2.text
    assert r2.json()["certId"] != cert["certId"]
    assert call("GET", f"/certificates/verify/{r2.json()['certId']}", None).json()["status"] == "Expired"
    assert mdb.certificates.count_documents({"certId": cert["certId"]}) == 1
    actions = {a["action"] for a in mdb.audit_logs.find({"target_id": C1}, {"action": 1})} | {a.get("action") for a in mdb.audit_logs.find({"detail": {"$regex": cert["certId"]}}, {"action": 1})}
    assert {"Certificate issued", "Certificate renewed", "Certificate revoked", "Certificate rule updated", "Lesson completed"} <= actions, actions


def test_issue_rejected_when_not_eligible(mdb, org_admin_token, learner_token):
    call("PUT", f"/progress/courses/{C2}/lessons/t2-b", learner_token, json={"completed": False})
    r = call("POST", "/certificates", org_admin_token, json={"courseId": C2, "userId": LEARNER, "templateId": "tpl-classic", "issuedAt": TODAY.isoformat()})
    assert r.status_code == 409 and "requirements" in r.json()["detail"]
