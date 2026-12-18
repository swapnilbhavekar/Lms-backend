"""Live classes (`live_sessions`, org-scoped). Mirrors LiveSessionItem in pages/LiveSessions.tsx.
`trainerId` keeps the existing trainer-profile id (used by attendance/trainer views); `trainerUserId` is the
assigned Trainer's MongoDB user id and is what permissions and conflict checks use."""
import re
from datetime import date as Date, datetime, timedelta, timezone
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from lib.auth import LEARNER, TRAINER, audit, current_member, new_id, now_iso, org_scope, require_perm
from lib.course_access import ACCESS_STATES, can_manage, load_course
from lib.notify_email import BRAND, app_url, notify_user
from lib.db import db

router = APIRouter(prefix="/live-sessions", tags=["live-sessions"])
HIDE = {"_id": 0, "org_id": 0, "created_at": 0, "created_by": 0, "updated_at": 0, "updated_by": 0, "deleted": 0}
LIVE = {"deleted": {"$ne": True}}
Status = Literal["Scheduled", "Live", "Completed", "Cancelled"]
Mark = Literal["Present", "Late", "Absent"]
REMINDER_STATUS = "Saved — reminders aren't sent automatically (no email/push service is connected)."


class Participant(BaseModel):
    model_config = ConfigDict(extra="ignore")
    userId: str
    attendance: Optional[Mark] = None


class Recording(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=300)
    url: str = Field(min_length=1, max_length=2000)


class Reminders(BaseModel):
    day: bool = True
    hour: bool = True
    quarter: bool = False
    email: bool = True
    inApp: bool = True


class SessionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    trainerId: str = Field(min_length=1)
    trainerUserId: str = ""
    courseId: str = Field(min_length=1)
    batch: str = ""
    date: str
    time: str
    duration: int = Field(ge=15, le=600)
    provider: Literal["Zoom", "Microsoft Teams", "Google Meet", "Custom Link"]
    meetingUrl: str = ""
    password: Optional[str] = ""
    status: Status = "Scheduled"

    @field_validator("date")
    @classmethod
    def _date(cls, v: str) -> str:
        Date.fromisoformat(v)
        return v

    @field_validator("time")
    @classmethod
    def _time(cls, v: str) -> str:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
            raise ValueError("Time must be HH:MM")
        return v

    @field_validator("meetingUrl")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^https?://.+", v, re.I):
            raise ValueError("Meeting link must start with http(s)://")
        return v


class SessionOut(SessionIn):
    id: str
    endTime: str = ""
    participants: List[Participant] = []
    reminders: Reminders = Reminders()
    reminderStatus: str = REMINDER_STATUS
    recordings: List[Recording] = []
    registrationLog: List[dict] = []


class SessionImport(SessionOut):
    id: str = Field(min_length=1, max_length=64)


class RegisterIn(BaseModel):
    userIds: List[str] = Field(min_length=1, max_length=2000)


class RegisterResult(BaseModel):
    session: SessionOut
    registered: List[str]
    skipped: List[dict]


class RecordingIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    url: str = Field(min_length=1, max_length=2000)


class AttendanceIn(BaseModel):
    marks: Dict[str, Optional[Mark]]


# ---------------------------------------------------------------- helpers

def _end(time: str, duration: int) -> str:
    t = datetime.strptime(time, "%H:%M") + timedelta(minutes=duration)
    return t.strftime("%H:%M")


def _minutes(time: str) -> int:
    return int(time[:2]) * 60 + int(time[3:5])


async def _enrolled(member: dict, course_id: str, user_ids: list) -> set:
    return set(await db.enrollments.distinct("userId", {**org_scope(member), "targetType": "course", "targetId": course_id,
                                                        "userId": {"$in": user_ids}, "state": {"$in": ACCESS_STATES}}))


def _is_session_trainer(s: dict, member: dict) -> bool:
    return member["role"] == TRAINER and s.get("trainerUserId") == member["id"]


async def _can_manage_session(course_id: str, member: dict, session: dict | None = None) -> dict:
    course = await load_course(course_id, member)
    if can_manage(course, member) or (session is not None and _is_session_trainer(session, member)):
        return course
    raise HTTPException(status_code=403, detail="Only administrators or the course's assigned trainers can manage this session.")


async def _check_trainer(body: SessionIn, member: dict):
    if not body.trainerUserId:
        raise HTTPException(status_code=422, detail="This trainer profile isn't linked to a Trainer user account — link it in Trainers first.")
    t = await db.users.find_one({**org_scope(member), "id": body.trainerUserId}, {"_id": 0, "role": 1, "status": 1, "name": 1})
    if not t or t.get("role") != TRAINER:
        raise HTTPException(status_code=422, detail="Assign a trainer from your organization.")
    if t.get("status") != "Active":
        raise HTTPException(status_code=422, detail=f"{t.get('name', 'This trainer')} isn't active and can't be assigned.")


async def _check_conflict(body: SessionIn, member: dict, exclude_id: str | None = None):
    if body.status in ("Cancelled", "Completed"):
        return
    start, end = _minutes(body.time), _minutes(body.time) + body.duration
    q = {**org_scope(member), **LIVE, "trainerUserId": body.trainerUserId, "date": body.date, "status": {"$in": ["Scheduled", "Live"]}}
    if exclude_id:
        q["id"] = {"$ne": exclude_id}
    for s in await db.live_sessions.find(q, {"_id": 0, "title": 1, "time": 1, "duration": 1}).to_list(200):
        if start < _minutes(s["time"]) + s["duration"] and _minutes(s["time"]) < end:
            raise HTTPException(status_code=409, detail=f"Trainer already has “{s['title']}” at {s['time']}–{_end(s['time'], s['duration'])} that day.")


async def _get(session_id: str, member: dict) -> dict:
    s = await db.live_sessions.find_one({**org_scope(member), **LIVE, "id": session_id}, HIDE)
    if not s:
        raise HTTPException(status_code=404, detail="Session not found")
    return s


def _for_learner(s: dict, member: dict) -> dict:
    """Learners see only their own registration; the passcode only once registered."""
    mine = [p for p in s.get("participants", []) if p["userId"] == member["id"]]
    return {**s, "participants": mine, "password": s.get("password") if mine else "", "registrationLog": []}


async def _visible(member: dict) -> dict:
    q = {**org_scope(member), **LIVE}
    if "courses.manage" in member["permissions"]:
        return q
    if member["role"] == TRAINER:
        cids = await db.courses.distinct("id", {**q, "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})
        return {**q, "$or": [{"trainerUserId": member["id"]}, {"courseId": {"$in": cids}}]}
    if member["role"] == LEARNER:
        cids = await db.enrollments.distinct("targetId", {**q, "userId": member["id"], "targetType": "course", "state": {"$in": ACCESS_STATES}})
        return {**q, "courseId": {"$in": cids}}
    return q  # other staff roles (e.g. reporting) — read only


async def _view(session_id: str, member: dict) -> dict:
    s = await db.live_sessions.find_one({**await _visible(member), "id": session_id}, HIDE)
    if not s:
        raise HTTPException(status_code=404, detail="Session not found")
    return _for_learner(s, member) if member["role"] == LEARNER else s


async def _save(session_id: str, member: dict, update: dict) -> dict:
    await db.live_sessions.update_one({**org_scope(member), "id": session_id}, {**update, "$set": {**update.get("$set", {}), "updated_at": now_iso(), "updated_by": member["id"]}})
    return await _view(session_id, member)


# ---------------------------------------------------------------- sessions

@router.get("", response_model=List[SessionOut])
async def list_sessions(member: dict = Depends(current_member), date_from: str = "", date_to: str = "", status: str = "", course_id: str = ""):
    q = await _visible(member)
    if date_from or date_to:
        q["date"] = {**({"$gte": date_from} if date_from else {}), **({"$lte": date_to} if date_to else {})}
    if status:
        q["status"] = status
    if course_id:
        q["courseId"] = course_id
    rows = await db.live_sessions.find(q, HIDE).sort([("date", 1), ("time", 1)]).to_list(5000)
    return [_for_learner(s, member) for s in rows] if member["role"] == LEARNER else rows


@router.get("/{session_id}", response_model=SessionOut)
async def get_session(session_id: str, member: dict = Depends(current_member)):
    return await _view(session_id, member)


@router.post("", response_model=SessionOut, status_code=201)
async def create_session(body: SessionIn, request: Request, member: dict = Depends(current_member)):
    course = await _can_manage_session(body.courseId, member)
    await _check_trainer(body, member)
    await _check_conflict(body, member)
    sid = new_id("ses")
    doc = {**body.model_dump(), "id": sid, "endTime": _end(body.time, body.duration), "participants": [], "reminders": Reminders().model_dump(),
           "recordings": [], "registrationLog": [], **org_scope(member), "created_at": now_iso(), "created_by": member["id"]}
    await db.live_sessions.insert_one(doc)
    await audit(member, "Live session scheduled", "course", body.courseId, course["name"], f"{body.title} · {body.date} {body.time}", request)
    await _session_emails(member, request, sid, body, course["name"], learners=True)
    return await _view(sid, member)


async def _session_emails(member: dict, request: Request, sid: str, body: SessionIn, course_name: str, learners: bool):
    """Assigned trainer (and, for a new session, the course's enrolled learners) — after the save succeeded."""
    details = [("Session", body.title), ("Course", course_name), ("When", f"{body.date} {body.time} ({body.duration} min)")]
    org = org_scope(member)
    if body.trainerUserId:
        await notify_user(org, body.trainerUserId, key=f"session-{sid}-trainer-{body.trainerUserId}",
                          subject=f"Live session assigned: {body.title}"[:150], heading="You've been assigned a live session",
                          intro="You are the trainer for this live session.", details=details,
                          cta_label="Open my live sessions", url=app_url(request, "/dashboard/trainer/live"))
    if learners and body.status == "Scheduled":
        for uid in await db.enrollments.distinct("userId", {**org, "targetType": "course", "targetId": body.courseId, "state": {"$in": ACCESS_STATES}}):
            if uid != body.trainerUserId:
                await notify_user(org, uid, key=f"session-{sid}-learner-{uid}", subject=f"New live session: {body.title}"[:150],
                                  heading="A live session has been scheduled", intro="A new live session was scheduled for a course you're enrolled in.",
                                  details=details, cta_label="Open live classes", url=app_url(request, "/dashboard/learner/live"))


@router.put("/{session_id}", response_model=SessionOut)
async def update_session(session_id: str, body: SessionIn, request: Request, member: dict = Depends(current_member)):
    old = await _get(session_id, member)
    course = await _can_manage_session(old["courseId"], member, old)
    if body.courseId != old["courseId"]:
        await _can_manage_session(body.courseId, member)
    reassigning = body.trainerUserId != old.get("trainerUserId") or body.trainerId != old.get("trainerId")
    if reassigning and not can_manage(course, member):
        # Conducting a session is not enough to hand it to someone else: reassignment needs course management
        # (courses.manage, or being an assigned trainer of the course) — the same right as scheduling it.
        raise HTTPException(status_code=403, detail="Only administrators or the course's assigned trainers can change a session's trainer.")
    if reassigning or body.status in ("Scheduled", "Live"):
        await _check_trainer(body, member)
    await _check_conflict(body, member, session_id)
    s = await _save(session_id, member, {"$set": {**body.model_dump(), "endTime": _end(body.time, body.duration)}})
    await audit(member, "Live session updated", "course", body.courseId, course["name"], f"{body.title} · {body.status}", request)
    if reassigning and body.trainerUserId and body.trainerUserId != old.get("trainerUserId"):
        await _session_emails(member, request, session_id, body, course["name"], learners=False)
    return s


@router.post("/{session_id}/cancel", response_model=SessionOut)
async def cancel_session(session_id: str, request: Request, member: dict = Depends(current_member)):
    old = await _get(session_id, member)
    course = await _can_manage_session(old["courseId"], member, old)
    if old["status"] == "Completed":
        raise HTTPException(status_code=409, detail="A completed session can't be cancelled.")
    s = await _save(session_id, member, {"$set": {"status": "Cancelled"}})
    await audit(member, "Live session cancelled", "course", old["courseId"], course["name"], old["title"], request)
    return s


@router.delete("/{session_id}", status_code=204)
async def delete_session(session_id: str, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    old = await _get(session_id, member)
    if old["status"] == "Completed" or any(p.get("attendance") for p in old.get("participants", [])) or old.get("recordings"):
        raise HTTPException(status_code=409, detail="This session has attendance or recordings — cancel it instead of deleting.")
    # Soft delete: the record stays for audit/history but disappears from every query.
    await db.live_sessions.update_one({**org_scope(member), "id": session_id}, {"$set": {"deleted": True, "deleted_at": now_iso(), "deleted_by": member["id"]}})
    await audit(member, "Live session deleted", "course", old["courseId"], "", old["title"], request)


# ---------------------------------------------------------------- registrations

@router.post("/{session_id}/registrations", response_model=RegisterResult)
async def register(session_id: str, body: RegisterIn, request: Request, member: dict = Depends(current_member)):
    s = await _get(session_id, member)
    ids = list(dict.fromkeys(body.userIds))
    if member["role"] == LEARNER:
        if ids != [member["id"]]:
            raise HTTPException(status_code=403, detail="You can only register yourself.")
    else:
        await _can_manage_session(s["courseId"], member, s)
    if s["status"] in ("Cancelled", "Completed"):
        raise HTTPException(status_code=409, detail=f"This session is {s['status'].lower()} — registration is closed.")
    users = {u["id"]: u for u in await db.users.find({**org_scope(member), "id": {"$in": ids}}, {"_id": 0, "id": 1, "role": 1, "status": 1}).to_list(len(ids))}
    enrolled = await _enrolled(member, s["courseId"], ids)
    have = {p["userId"] for p in s.get("participants", [])}
    added, skipped = [], []
    for uid in ids:
        u = users.get(uid)
        reason = ("User not found in your organization" if not u else "Only learners can register" if u["role"] != LEARNER else "Account is not active" if u["status"] != "Active"
                  else "Not enrolled in this session's course" if uid not in enrolled else "Already registered" if uid in have else None)
        if reason:
            skipped.append({"userId": uid, "reason": reason})
        else:
            added.append(uid)
    if added:
        at = now_iso()
        # $ne guard on each push keeps concurrent requests from creating duplicate registrations
        for uid in added:
            await db.live_sessions.update_one({**org_scope(member), "id": session_id, "participants.userId": {"$ne": uid}},
                                              {"$push": {"participants": {"userId": uid}, "registrationLog": {"userId": uid, "action": "Registered", "at": at, "by": member["name"]}}})
        await audit(member, "Session registrations", "course", s["courseId"], "", f"{s['title']}: {len(added)} registered, {len(skipped)} skipped", request)
    return {"session": await _view(session_id, member), "registered": added, "skipped": skipped}


@router.delete("/{session_id}/registrations/{user_id}", response_model=SessionOut)
async def unregister(session_id: str, user_id: str, request: Request, member: dict = Depends(current_member)):
    s = await _get(session_id, member)
    if member["role"] == LEARNER:
        if user_id != member["id"]:
            raise HTTPException(status_code=403, detail="You can only cancel your own registration.")
    else:
        await _can_manage_session(s["courseId"], member, s)
    p = next((p for p in s.get("participants", []) if p["userId"] == user_id), None)
    if not p:
        raise HTTPException(status_code=404, detail="Not registered for this session.")
    if p.get("attendance"):
        raise HTTPException(status_code=409, detail="Attendance is already recorded for this learner — the registration can't be cancelled.")
    out = await _save(session_id, member, {"$pull": {"participants": {"userId": user_id}},
                                           "$push": {"registrationLog": {"userId": user_id, "action": "Cancelled", "at": now_iso(), "by": member["name"]}}})
    await audit(member, "Session registration cancelled", "course", s["courseId"], "", s["title"], request)
    return out


# ---------------------------------------------------------------- reminders, recordings, attendance

@router.put("/{session_id}/reminders", response_model=SessionOut)
async def save_reminders(session_id: str, body: Reminders, member: dict = Depends(current_member)):
    s = await _get(session_id, member)
    await _can_manage_session(s["courseId"], member, s)
    return await _save(session_id, member, {"$set": {"reminders": body.model_dump()}})


@router.post("/{session_id}/recordings", response_model=SessionOut)
async def add_recording(session_id: str, body: RecordingIn, request: Request, member: dict = Depends(current_member)):
    s = await _get(session_id, member)
    await _can_manage_session(s["courseId"], member, s)
    if s["status"] != "Completed":
        raise HTTPException(status_code=409, detail="Mark the session as Completed before adding recordings.")
    if not re.match(r"^(https?://|/api/files/).+", body.url.strip(), re.I):
        raise HTTPException(status_code=422, detail="Recording link must start with http(s)://")
    out = await _save(session_id, member, {"$push": {"recordings": {"id": new_id("rec"), "title": body.title.strip(), "url": body.url.strip()}}})
    await audit(member, "Session recording added", "course", s["courseId"], "", f"{s['title']}: {body.title.strip()}", request)
    return out


@router.delete("/{session_id}/recordings/{recording_id}", response_model=SessionOut)
async def remove_recording(session_id: str, recording_id: str, member: dict = Depends(current_member)):
    s = await _get(session_id, member)
    await _can_manage_session(s["courseId"], member, s)
    return await _save(session_id, member, {"$pull": {"recordings": {"id": recording_id}}})


@router.put("/{session_id}/attendance", response_model=SessionOut)
async def save_attendance(session_id: str, body: AttendanceIn, request: Request, member: dict = Depends(current_member)):
    """Stores the existing attendance marks on registered participants (Attendance module workflow unchanged)."""
    s = await _get(session_id, member)
    await _can_manage_session(s["courseId"], member, s)
    parts = s.get("participants", [])
    unknown = [u for u in body.marks if u not in {p["userId"] for p in parts}]
    if unknown:
        raise HTTPException(status_code=422, detail="Attendance can only be recorded for registered learners.")
    for p in parts:
        if p["userId"] in body.marks:
            p["attendance"] = body.marks[p["userId"]]
    out = await _save(session_id, member, {"$set": {"participants": parts}})
    await audit(member, "Attendance recorded", "course", s["courseId"], "", f"{s['title']}: {len(body.marks)} marks", request)
    return out


# ---------------------------------------------------------------- one-time migration

@router.post("/import", response_model=List[SessionOut])
async def import_sessions(items: List[SessionImport], request: Request, member: dict = Depends(require_perm("courses.manage"))):
    """Moves the browser session list once per organization; ids kept, existing server records never overwritten."""
    res = await db.organizations.update_one({"id": member["org_id"], "live_sessions_imported": {"$ne": True}}, {"$set": {"live_sessions_imported": True}})
    if res.matched_count:
        courses = set(await db.courses.distinct("id", org_scope(member)))
        existing = set(await db.live_sessions.distinct("id", org_scope(member)))
        users = set(await db.users.distinct("id", org_scope(member)))
        docs = []
        for s in items:
            if s.courseId not in courses or s.id in existing:
                continue
            d = s.model_dump()
            d["participants"] = [p for p in d["participants"] if p["userId"] in users]
            d.update({"endTime": _end(s.time, s.duration), "reminderStatus": REMINDER_STATUS, **org_scope(member), "created_at": now_iso(), "created_by": member["id"]})
            docs.append(d)
        if docs:
            await db.live_sessions.insert_many(docs)
        await audit(member, "Live sessions imported", "organization", member["org_id"], "", f"{len(docs)} sessions", request)
    return await list_sessions(member)
