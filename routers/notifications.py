"""Admin notifications (collection `notifications`). Mirror: AdminNotification in frontend/src/lib/adminNotifications.ts.

Generated from existing records — the same events the admin bell showed before: pending enrollment requests, exam attempts
awaiting manual marks, assignment submissions pending evaluation, scheduled live classes today/tomorrow, and certificates
expiring within 30 days. Each event has a stable id (one document per event per organization → no duplicates); events
that no longer apply are marked inactive (kept for read history). Read state is per user (`readBy`). In-app only.
Visibility: Enrollment → enrollments.manage; Evaluation → exams.manage; Certificate → courses.manage; Live class → staff.
Trainers only see events for their assigned courses; institute-bound Training Managers only their institute's learners.
"""
from datetime import date, timedelta
from typing import List, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from lib.auth import LEARNER, TRAINER, current_member, institute_scope, now_iso, org_scope
from lib.dates import today_iso
from lib.db import db
from routers.certificates import _status as cert_status
from routers.exams import _result as exam_result

router = APIRouter(prefix="/notifications", tags=["notifications"])
EXPIRY_WINDOW_DAYS = 30
KIND_PERM = {"Enrollment": "enrollments.manage", "Evaluation": "exams.manage", "Certificate": "courses.manage", "Live class": None}


class AdminNotification(BaseModel):
    id: str
    kind: Literal["Enrollment", "Evaluation", "Live class", "Certificate"]
    title: str
    detail: str
    at: str
    link: str
    read: bool = False


class ReadIn(BaseModel):
    ids: List[str] = Field(max_length=5000)
    read: bool = True


async def _events(org: dict) -> list[dict]:
    """Current events for the organization, built from the existing collections."""
    users = {u["id"]: u["name"] async for u in db.users.find(org, {"_id": 0, "id": 1, "name": 1})}
    courses = {c["id"]: c["name"] async for c in db.courses.find(org, {"_id": 0, "id": 1, "name": 1})}
    name = lambda uid: users.get(uid, "A learner")  # noqa: E731
    out: list[dict] = []
    async for r in db.enrollments.find({**org, "state": "Pending"}, {"_id": 0, "id": 1, "userId": 1, "targetType": 1, "targetId": 1, "requestedOn": 1}):
        course = r["targetType"] == "course"
        out.append({"id": f"enr-{r['id']}", "kind": "Enrollment", "title": "Enrollment request awaiting approval", "userId": r["userId"],
                    "courseId": r["targetId"] if course else "", "detail": f"{name(r['userId'])} · {courses.get(r['targetId'], 'a course') if course else 'learning path'}",
                    "at": r.get("requestedOn") or "", "link": "/enrollments"})
    exams = {e["id"]: e async for e in db.exams.find(org, {"_id": 0})}
    async for a in db.exam_attempts.find({**org, "submittedAt": {"$nin": [None, ""]}}, {"_id": 0}):
        exam = exams.get(a["examId"])
        if exam and exam_result(exam, a)["pending"] > 0:
            out.append({"id": f"att-{a['id']}", "kind": "Evaluation", "title": "Exam answers need manual evaluation", "userId": a["userId"], "courseId": exam.get("courseId", ""),
                        "detail": f"{name(a['userId'])} · {exam['title']}", "at": a["submittedAt"], "link": "/examinations"})
    assignments = {x["id"]: x async for x in db.assignments.find(org, {"_id": 0, "id": 1, "title": 1, "courseId": 1})}
    async for s in db.assignment_submissions.find({**org, "evaluation": "Pending"}, {"_id": 0, "id": 1, "userId": 1, "assignmentId": 1, "submittedAt": 1}):
        asg = assignments.get(s["assignmentId"], {})
        out.append({"id": f"sub-{s['id']}", "kind": "Evaluation", "title": "Assignment submission pending evaluation", "userId": s["userId"], "courseId": asg.get("courseId", ""),
                    "detail": f"{name(s['userId'])} · {asg.get('title', 'assignment')}", "at": s.get("submittedAt") or "", "link": "/assignments"})
    today = today_iso()
    tomorrow = (date.fromisoformat(today) + timedelta(days=1)).isoformat()
    async for s in db.live_sessions.find({**org, "status": "Scheduled", "date": {"$in": [today, tomorrow]}, "deleted": {"$ne": True}}, {"_id": 0, "id": 1, "title": 1, "date": 1, "time": 1, "participants": 1, "courseId": 1}):
        out.append({"id": f"ses-{s['id']}-{s['date']}", "kind": "Live class", "title": f"Live class {'today' if s['date'] == today else 'tomorrow'} at {s['time']}", "userId": "",
                    "courseId": s["courseId"], "detail": f"{s['title']} · {len(s.get('participants') or [])} registered", "at": f"{s['date']}T{s['time']}", "link": "/courses/live-sessions"})
    until = (date.fromisoformat(today) + timedelta(days=EXPIRY_WINDOW_DAYS)).isoformat()
    async for c in db.certificates.find({**org, "expiresAt": {"$nin": [None, ""], "$lte": until}}, {"_id": 0}):
        if cert_status(c, today) == "Active":
            out.append({"id": f"cert-{c['id']}-{c['expiresAt']}", "kind": "Certificate", "title": "Certificate expiring soon", "userId": c["userId"],
                        "courseId": c["targetId"] if c.get("targetType") == "course" else "", "detail": f"{c['learnerName']} · {c['targetName']} · expires {c['expiresAt']}",
                        "at": c["expiresAt"], "link": "/certificates"})
    return out


async def _sync(org: dict) -> None:
    events = await _events(org)
    for e in events:  # one document per event id — re-running never duplicates
        await db.notifications.update_one({**org, "id": e["id"]}, {"$setOnInsert": {"readBy": []}, "$set": {**e, "active": True}}, upsert=True)
    await db.notifications.update_many({**org, "active": True, "id": {"$nin": [e["id"] for e in events]}}, {"$set": {"active": False}})


@router.get("", response_model=list[AdminNotification])
async def list_notifications(member: dict = Depends(current_member)):
    if member["role"] == LEARNER:
        raise HTTPException(status_code=403, detail="Not available for learners.")
    org = org_scope(member)
    await _sync(org)
    kinds = [k for k, p in KIND_PERM.items() if p is None or p in member["permissions"]]
    q: dict = {**org, "active": True, "kind": {"$in": kinds}}
    if member["role"] == TRAINER:
        q["courseId"] = {"$in": await db.courses.distinct("id", {**org, "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})}
    if institute_scope(member).get("institute_id"):
        q["userId"] = {"$in": ["", *await db.users.distinct("id", institute_scope(member))]}
    docs = await db.notifications.find(q, {"_id": 0}).sort("at", -1).to_list(2000)
    return [{**d, "read": member["id"] in d.get("readBy", [])} for d in docs]


# ---------------------------------------------------------------- learner read state
# Learner notifications are derived in the learner portal (lib/learner.tsx); only WHICH of them a learner has read is
# stored here — one doc per learner in `learner_notification_reads` {org_id, userId, ids}. Identity/org from the session.
class LearnerReadIn(BaseModel):
    ids: List[str] = Field(max_length=500)
    read: bool = True


class LearnerReadOut(BaseModel):
    ids: List[str]


LEARNER_READ_CAP = 5000  # most recent ids kept per learner


def _learner_only(member: dict):
    if member["role"] != LEARNER:
        raise HTTPException(status_code=403, detail="Available to learners only.")


@router.get("/learner/read", response_model=LearnerReadOut)
async def learner_read_state(member: dict = Depends(current_member)):
    _learner_only(member)
    doc = await db.learner_notification_reads.find_one({**org_scope(member), "userId": member["id"]}, {"_id": 0, "ids": 1})
    return {"ids": (doc or {}).get("ids", [])}


@router.post("/learner/read", response_model=LearnerReadOut)
async def set_learner_read_state(body: LearnerReadIn, member: dict = Depends(current_member)):
    _learner_only(member)
    if any(not isinstance(i, str) or not i or len(i) > 200 for i in body.ids):
        raise HTTPException(status_code=422, detail="Invalid notification id.")
    key = {**org_scope(member), "userId": member["id"]}
    current = ((await db.learner_notification_reads.find_one(key, {"_id": 0, "ids": 1})) or {}).get("ids", [])
    ids = list(dict.fromkeys([*current, *body.ids])) if body.read else [i for i in current if i not in set(body.ids)]
    ids = ids[-LEARNER_READ_CAP:]
    await db.learner_notification_reads.update_one(key, {"$set": {"ids": ids, "updated_at": now_iso()}}, upsert=True)
    return {"ids": ids}


@router.post("/read", response_model=dict)
async def mark_read(body: ReadIn, member: dict = Depends(current_member)):
    if member["role"] == LEARNER:
        raise HTTPException(status_code=403, detail="Not available for learners.")
    op = {"$addToSet": {"readBy": member["id"]}} if body.read else {"$pull": {"readBy": member["id"]}}
    res = await db.notifications.update_many({**org_scope(member), "id": {"$in": body.ids}}, op)
    return {"updated": res.modified_count}
