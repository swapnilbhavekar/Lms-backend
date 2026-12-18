"""Attendance rules & session notes, and per-course enrollment settings.

Collections (org-scoped): `attendance_rules` (org+courseId → threshold %), `attendance_meta` (org+sessionId → submission
status + correction log; the marks themselves stay on live-session participants), `enrollment_settings`
(org+courseId → selfEnroll, approval). Certificates use the attendance threshold (routers/certificates.py).
Access: read — staff with courses/enrollments view rights; attendance rules — admins with courses.manage or the course's
trainers; session notes — whoever may manage the session (same rule as marking); enrollment settings — enrollments.manage.
"""
from fastapi import APIRouter, Depends, HTTPException, Request

from lib.auth import LEARNER, audit, current_member, now_iso, org_scope, require_perm
from lib.course_access import ACCESS_STATES, can_manage, load_course
from lib.db import db
from models.course_rules import AttendanceImportIn, AttendanceRequirementOut, AttendanceRuleIn, AttendanceSettingsOut, EnrollSettings, EnrollSettingsImportIn, SessionMeta
from routers.live_sessions import _can_manage_session

router = APIRouter(tags=["course-rules"])
DEFAULT_THRESHOLD = 75


def _staff(member: dict):
    if member["role"] == LEARNER:
        raise HTTPException(status_code=403, detail="Not available for learners.")


async def attendance_threshold(org: dict, course_id: str) -> int | None:
    """Configured attendance threshold for a course, or None when the course has none."""
    r = await db.attendance_rules.find_one({**org, "courseId": course_id}, {"_id": 0, "threshold": 1})
    return r["threshold"] if r else None


# ---------------------------------------------------------------- attendance
@router.get("/attendance/settings", response_model=AttendanceSettingsOut)
async def attendance_settings(member: dict = Depends(current_member)):
    _staff(member)
    org = org_scope(member)
    rules = {r["courseId"]: r["threshold"] async for r in db.attendance_rules.find(org, {"_id": 0, "courseId": 1, "threshold": 1})}
    meta = {m.pop("sessionId"): m async for m in db.attendance_meta.find(org, {"_id": 0, "org_id": 0, "updated_at": 0, "updated_by": 0})}
    return {"rules": rules, "meta": meta}


@router.get("/attendance/requirements", response_model=list[AttendanceRequirementOut])
async def my_attendance_requirements(member: dict = Depends(current_member)):
    """Learners only: the required attendance % for each course THEY are enrolled in (Approved/Completed), from the same
    `attendance_rules` staff configure (server default when a course has none). Only courseId + threshold are returned —
    no session notes, correction logs or other learners' data. Staff keep using /attendance/settings."""
    if member["role"] != LEARNER:
        raise HTTPException(status_code=403, detail="Available to learners only.")
    org = org_scope(member)
    cids = await db.enrollments.distinct("targetId", {**org, "deleted": {"$ne": True}, "userId": member["id"], "targetType": "course", "state": {"$in": ACCESS_STATES}})
    rules = {r["courseId"]: r["threshold"] async for r in db.attendance_rules.find({**org, "courseId": {"$in": cids}}, {"_id": 0, "courseId": 1, "threshold": 1})}
    return [{"courseId": cid, "threshold": rules.get(cid, DEFAULT_THRESHOLD)} for cid in sorted(cids)]


@router.put("/attendance/rules/{course_id}", response_model=AttendanceRuleIn)
async def save_attendance_rule(course_id: str, body: AttendanceRuleIn, request: Request, member: dict = Depends(current_member)):
    course = await load_course(course_id, member)
    if not can_manage(course, member):
        raise HTTPException(status_code=403, detail="Only administrators or the course's trainers can change its attendance rule.")
    await db.attendance_rules.update_one({**org_scope(member), "courseId": course_id},
                                         {"$set": {"threshold": body.threshold, "updated_at": now_iso(), "updated_by": member["id"]}}, upsert=True)
    await audit(member, "Attendance rule updated", "course", course_id, course.get("name", ""), f"{body.threshold}%", request)
    return body


@router.put("/attendance/sessions/{session_id}/meta", response_model=SessionMeta)
async def save_session_meta(session_id: str, body: SessionMeta, request: Request, member: dict = Depends(current_member)):
    session = await db.live_sessions.find_one({**org_scope(member), "id": session_id, "deleted": {"$ne": True}}, {"_id": 0})
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    await _can_manage_session(session["courseId"], member, session)
    old = await db.attendance_meta.find_one({**org_scope(member), "sessionId": session_id}, {"_id": 0, "status": 1}) or {}
    data = body.model_dump(by_alias=True)
    await db.attendance_meta.update_one({**org_scope(member), "sessionId": session_id}, {"$set": {**data, "updated_at": now_iso(), "updated_by": member["id"]}}, upsert=True)
    if old.get("status", "Draft") != body.status:
        await audit(member, "Attendance submitted" if body.status == "Submitted" else "Attendance reopened", "live_session", session_id, session.get("title", ""), "", request)
    return data


@router.post("/attendance/import", response_model=AttendanceSettingsOut)
async def import_attendance(body: AttendanceImportIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    """One-time move of this browser's attendance rules and session notes (once per org; never overwrites)."""
    org = org_scope(member)
    if (await db.organizations.update_one({"id": member["org_id"], "attendance_settings_imported": {"$ne": True}}, {"$set": {"attendance_settings_imported": True}})).matched_count:
        courses = set(await db.courses.distinct("id", org))
        sessions = set(await db.live_sessions.distinct("id", org))
        at = now_iso()
        for cid, t in body.rules.items():
            if cid in courses and 0 <= t <= 100:
                await db.attendance_rules.update_one({**org, "courseId": cid}, {"$setOnInsert": {"threshold": int(t), "updated_at": at}}, upsert=True)
        for sid, m in body.meta.items():
            if sid in sessions:
                await db.attendance_meta.update_one({**org, "sessionId": sid}, {"$setOnInsert": {**m.model_dump(by_alias=True), "updated_at": at}}, upsert=True)
        await audit(member, "Attendance settings imported", "organization", member["org_id"], "", f"{len(body.rules)} rules, {len(body.meta)} sessions", request)
    return await attendance_settings(member)


# ---------------------------------------------------------------- enrollment settings
@router.get("/enrollment-settings", response_model=dict[str, EnrollSettings])
async def list_enrollment_settings(member: dict = Depends(current_member)):
    q = org_scope(member)
    if member["role"] == LEARNER:  # learners: only courses they can discover (published + public)
        q = {**q, "courseId": {"$in": await db.courses.distinct("id", {**org_scope(member), "status": "Published",
                                                                       "settings.visibility": {"$in": ["Public", None]}})}}
    else:
        _staff(member)
    return {r["courseId"]: {"selfEnroll": r["selfEnroll"], "approval": r["approval"]}
            async for r in db.enrollment_settings.find(q, {"_id": 0, "courseId": 1, "selfEnroll": 1, "approval": 1})}


@router.put("/enrollment-settings/{course_id}", response_model=EnrollSettings)
async def save_enrollment_settings(course_id: str, body: EnrollSettings, request: Request, member: dict = Depends(require_perm("enrollments.manage"))):
    course = await load_course(course_id, member)
    data = {"selfEnroll": body.selfEnroll, "approval": body.approval and body.selfEnroll}  # approval only applies to self-enrollment
    await db.enrollment_settings.update_one({**org_scope(member), "courseId": course_id}, {"$set": {**data, "updated_at": now_iso(), "updated_by": member["id"]}}, upsert=True)
    await audit(member, "Enrollment settings updated", "course", course_id, course.get("name", ""),
                f"self-enrollment {'on' if data['selfEnroll'] else 'off'}{', approval required' if data['approval'] else ''}", request)
    return data


@router.post("/enrollment-settings/import", response_model=dict[str, EnrollSettings])
async def import_enrollment_settings(body: EnrollSettingsImportIn, request: Request, member: dict = Depends(require_perm("enrollments.manage"))):
    """One-time move of this browser's enrollment settings (once per org; never overwrites)."""
    org = org_scope(member)
    if (await db.organizations.update_one({"id": member["org_id"], "enrollment_settings_imported": {"$ne": True}}, {"$set": {"enrollment_settings_imported": True}})).matched_count:
        courses = set(await db.courses.distinct("id", org))
        at = now_iso()
        for cid, s in body.settings.items():
            if cid in courses:
                await db.enrollment_settings.update_one({**org, "courseId": cid}, {"$setOnInsert": {"selfEnroll": s.selfEnroll, "approval": s.approval and s.selfEnroll, "updated_at": at}}, upsert=True)
        await audit(member, "Enrollment settings imported", "organization", member["org_id"], "", f"{len(body.settings)} courses", request)
    return await list_enrollment_settings(member)
