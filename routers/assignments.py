"""Assignments + learner submissions (models mirror components/assignments/assignmentData.ts).
Collections: assignments, assignment_submissions (org-scoped, soft delete). Attachments are files in
Emergent managed storage (routers/files.py, purpose="submission"); only metadata + file id live here.
Authoring/evaluation: exams.manage + course rights (admin, or the course's assigned trainer)."""
from datetime import datetime, timezone
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from lib.auth import LEARNER, TRAINER, audit, current_member, new_id, now_iso, org_scope, require_perm
from lib.course_access import ACCESS_STATES, can_manage, load_course
from lib.db import db

router = APIRouter(tags=["assignments"])
HIDE = {"_id": 0, "org_id": 0, "deleted": 0, "created_at": 0, "created_by": 0, "updated_by": 0}
LIVE = {"deleted": {"$ne": True}}
FILE_TYPES = {"pdf", "docx", "pptx", "xlsx", "zip", "png", "jpg", "txt"}


class AssignmentIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = ""
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    instructions: str = Field(min_length=1)
    courseId: str = Field(min_length=1)
    lessonId: str = ""
    trainerId: str = ""  # assigned Trainer user id (optional)
    startAt: str = ""  # yyyy-mm-ddTHH:mm local (display) — window checks use the *Utc fields
    due: str = Field(min_length=1)
    startAtUtc: str = ""
    dueUtc: str = Field(min_length=1)
    maxMarks: float = Field(gt=0, le=10000)
    submissionType: Literal["Text and file", "Text only", "File only"] = "Text and file"
    fileTypes: List[str] = Field(min_length=1)
    maxFileMb: int = Field(ge=1, le=100)
    allowResubmission: bool = True
    status: Literal["Draft", "Published", "Closed"] = "Draft"
    updatedAt: str = ""


class SubmittedFile(BaseModel):
    name: str
    sizeKb: int
    type: str = ""
    fileId: Optional[str] = None
    url: Optional[str] = None


class Submission(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    assignmentId: str
    userId: str
    attemptNo: int
    text: str = ""
    file: Optional[SubmittedFile] = None
    submittedAt: str
    late: bool = False
    evaluation: Literal["Pending", "Evaluated", "Resubmission Required"] = "Pending"
    status: str = "Submitted"  # Submitted | Late | Evaluated | Resubmission Required (derived)
    marks: Optional[float] = None
    feedback: Optional[str] = None
    evaluatedAt: Optional[str] = None


class SubmitIn(BaseModel):
    text: str = ""
    fileId: Optional[str] = None


class EvaluateIn(BaseModel):
    evaluation: Literal["Evaluated", "Resubmission Required"]
    marks: Optional[float] = None
    feedback: str = ""


class ImportIn(BaseModel):
    assignments: List[AssignmentIn] = []
    submissions: List[Submission] = []


def _dt(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _status(s: dict) -> str:
    if s.get("evaluation") in ("Evaluated", "Resubmission Required"):
        return s["evaluation"]
    return "Late" if s.get("late") else "Submitted"


def _out(s: dict) -> dict:
    return {**s, "status": _status(s)}


async def _staff(course_id: str, member: dict) -> dict:
    course = await load_course(course_id, member)
    if "exams.manage" not in member["permissions"] or not can_manage(course, member):
        raise HTTPException(status_code=403, detail="Only administrators or the course's assigned trainers can manage this assignment.")
    return course


async def _get(aid: str, member: dict) -> dict:
    a = await db.assignments.find_one({**org_scope(member), **LIVE, "id": aid}, HIDE)
    if not a:
        raise HTTPException(status_code=404, detail="Assignment not found")
    return a


async def _scope_course_ids(member: dict) -> Optional[list]:
    """None = all org courses (admins); else the course ids this member may see."""
    if member["role"] == LEARNER:
        return await db.enrollments.distinct("targetId", {**org_scope(member), "userId": member["id"], "targetType": "course", "state": {"$in": ACCESS_STATES}})
    if "courses.manage" in member["permissions"]:
        return None
    if "exams.manage" in member["permissions"]:
        return await db.courses.distinct("id", {**org_scope(member), "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})
    raise HTTPException(status_code=403, detail="You don't have permission for this action.")


async def _validate(body: AssignmentIn, member: dict):
    if bad := [t for t in body.fileTypes if t not in FILE_TYPES]:
        raise HTTPException(status_code=422, detail=f"Unsupported file type: {', '.join(bad)}")
    if body.startAtUtc and _dt(body.startAtUtc) >= _dt(body.dueUtc):
        raise HTTPException(status_code=422, detail="The due date must be after the start date.")
    if body.trainerId:
        t = await db.users.find_one({**org_scope(member), "id": body.trainerId}, {"_id": 0, "role": 1, "status": 1})
        if not t or t.get("role") != TRAINER or t.get("status") != "Active":
            raise HTTPException(status_code=422, detail="Assign an active trainer from your organization.")
    if body.lessonId:
        content = await db.course_content.find_one({**org_scope(member), "courseId": body.courseId}, {"_id": 0, "modules": 1})
        course = await db.courses.find_one({**org_scope(member), "id": body.courseId}, {"_id": 0, "curriculum": 1})
        ids = {l["id"] for m in (content or {}).get("modules", []) for c in m["chapters"] for l in c["lessons"]} | \
              {l["id"] for m in (course or {}).get("curriculum", []) for l in m.get("lessons", [])}
        if body.lessonId not in ids:
            raise HTTPException(status_code=422, detail="The selected lesson doesn't belong to this course.")


# ---------------------------------------------------------------- assignments

@router.get("/assignments", response_model=List[AssignmentIn])
async def list_assignments(member: dict = Depends(current_member)):
    q = {**org_scope(member), **LIVE}
    cids = await _scope_course_ids(member)
    if cids is not None:
        q["courseId"] = {"$in": cids}
    if member["role"] == LEARNER:
        q["status"] = {"$ne": "Draft"}
    return await db.assignments.find(q, HIDE).sort("dueUtc", -1).to_list(5000)


@router.post("/assignments", response_model=AssignmentIn, status_code=201)
async def create_assignment(body: AssignmentIn, request: Request, member: dict = Depends(current_member)):
    course = await _staff(body.courseId, member)
    await _validate(body, member)
    n = await db.assignments.count_documents(org_scope(member))
    data = {**body.model_dump(), "id": body.id or f"ASG-{101 + n}-{new_id('x')[-4:]}", "updatedAt": now_iso()}
    if await db.assignments.find_one({**org_scope(member), "id": data["id"]}, {"_id": 1}):
        data["id"] = new_id("ASG")
    await db.assignments.insert_one({**data, **org_scope(member), "created_at": now_iso(), "created_by": member["id"]})
    await audit(member, "Assignment created", "course", body.courseId, course["name"], body.title, request)
    return data


@router.put("/assignments/{aid}", response_model=AssignmentIn)
async def update_assignment(aid: str, body: AssignmentIn, request: Request, member: dict = Depends(current_member)):
    old = await _get(aid, member)
    course = await _staff(old["courseId"], member)
    if body.courseId != old["courseId"]:
        await _staff(body.courseId, member)
    await _validate(body, member)
    if body.status == "Draft" and old["status"] != "Draft" and await db.assignment_submissions.find_one({**org_scope(member), **LIVE, "assignmentId": aid}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="Learners have already submitted — the assignment can't return to draft. Close it instead.")
    data = {**body.model_dump(), "id": aid, "updatedAt": now_iso()}
    await db.assignments.update_one({**org_scope(member), "id": aid}, {"$set": {**data, "updated_by": member["id"]}})
    await audit(member, "Assignment updated", "course", body.courseId, course["name"], f"{body.title} · {body.status}", request)
    return data


@router.delete("/assignments/{aid}", status_code=204)
async def delete_assignment(aid: str, request: Request, member: dict = Depends(current_member)):
    old = await _get(aid, member)
    course = await _staff(old["courseId"], member)
    at = now_iso()  # soft delete keeps submissions and marks recoverable
    await db.assignments.update_one({**org_scope(member), "id": aid}, {"$set": {"deleted": True, "deleted_at": at, "deleted_by": member["id"]}})
    await db.assignment_submissions.update_many({**org_scope(member), "assignmentId": aid}, {"$set": {"deleted": True, "deleted_at": at}})
    await audit(member, "Assignment deleted", "course", old["courseId"], course["name"], old["title"], request)


# ---------------------------------------------------------------- submissions

@router.get("/assignment-submissions", response_model=List[Submission])
async def list_submissions(member: dict = Depends(current_member)):
    q = {**org_scope(member), **LIVE}
    if member["role"] == LEARNER:
        q["userId"] = member["id"]
    else:
        aq = {**org_scope(member), **LIVE}
        cids = await _scope_course_ids(member)
        if cids is not None:
            aq["courseId"] = {"$in": cids}
        q["assignmentId"] = {"$in": await db.assignments.distinct("id", aq)}
    return [_out(s) for s in await db.assignment_submissions.find(q, HIDE).sort("submittedAt", -1).to_list(20000)]


@router.post("/assignments/{aid}/submissions", response_model=Submission, status_code=201)
async def submit(aid: str, body: SubmitIn, request: Request, member: dict = Depends(current_member)):
    if member["role"] != LEARNER:
        raise HTTPException(status_code=403, detail="Only learners submit assignments.")
    a = await _get(aid, member)
    if a["courseId"] not in (await _scope_course_ids(member) or []):
        raise HTTPException(status_code=403, detail="Enroll in this assignment's course first.")
    now = datetime.now(timezone.utc)
    history = await db.assignment_submissions.find({**org_scope(member), **LIVE, "assignmentId": aid, "userId": member["id"]}, HIDE).sort("attemptNo", -1).to_list(100)
    latest = history[0] if history else None
    late = now > _dt(a["dueUtc"])
    # Same rules as the existing UI (submitBlock), enforced here.
    if a["status"] != "Published":
        raise HTTPException(status_code=409, detail="This assignment is closed." if a["status"] == "Closed" else "This assignment isn't published.")
    if a.get("startAtUtc") and now < _dt(a["startAtUtc"]):
        raise HTTPException(status_code=409, detail=f"Submissions open on {a['startAt'].replace('T', ' ')}.")
    if not (latest and latest["evaluation"] == "Resubmission Required"):
        if late:
            raise HTTPException(status_code=409, detail="The submission deadline has passed.")
        if latest and latest["evaluation"] == "Evaluated":
            raise HTTPException(status_code=409, detail="This assignment has already been evaluated.")
        if latest and not a["allowResubmission"]:
            raise HTTPException(status_code=409, detail="Resubmission isn't allowed for this assignment.")
    text = body.text.strip()
    kind = a.get("submissionType", "Text and file")
    if kind == "Text only" and body.fileId:
        raise HTTPException(status_code=422, detail="This assignment accepts a text response only.")
    if kind == "File only" and not body.fileId:
        raise HTTPException(status_code=422, detail="Attach a file to submit.")
    if not text and not body.fileId:
        raise HTTPException(status_code=422, detail="Add a response or attach a file.")
    file = None
    if body.fileId:
        f = await db.files.find_one({**org_scope(member), "id": body.fileId, "is_deleted": False, "created_by": member["id"], "purpose": "submission"}, {"_id": 0})
        if not f or f["courseId"] != a["courseId"]:
            raise HTTPException(status_code=422, detail="The attached file wasn't found — upload it again.")
        ext = f["original_filename"].rsplit(".", 1)[-1].lower() if "." in f["original_filename"] else ""
        if ext not in a["fileTypes"]:
            raise HTTPException(status_code=422, detail=f"File type .{ext} is not allowed. Allowed: {', '.join('.' + t for t in a['fileTypes'])}.")
        if f["size"] > a["maxFileMb"] * 1024 * 1024:
            raise HTTPException(status_code=422, detail=f"File is larger than {a['maxFileMb']} MB.")
        file = {"name": f["original_filename"], "sizeKb": max(1, round(f["size"] / 1024)), "type": f["content_type"], "fileId": f["id"], "url": f"/api/files/{f['id']}"}
    doc = {"id": new_id("SUB"), "assignmentId": aid, "userId": member["id"], "attemptNo": (latest["attemptNo"] if latest else 0) + 1, "text": text, "file": file,
           "submittedAt": now.isoformat(), "late": late, "evaluation": "Pending", **org_scope(member), "created_at": now_iso(), "created_by": member["id"]}
    await db.assignment_submissions.insert_one(dict(doc))
    await audit(member, "Assignment submitted", "assignment", aid, a["title"], f"attempt {doc['attemptNo']}{' (late)' if late else ''}", request)
    return _out({k: v for k, v in doc.items() if k not in HIDE})


@router.put("/assignment-submissions/{sid}/evaluation", response_model=Submission)
async def evaluate(sid: str, body: EvaluateIn, request: Request, member: dict = Depends(current_member)):
    s = await db.assignment_submissions.find_one({**org_scope(member), **LIVE, "id": sid}, HIDE)
    if not s:
        raise HTTPException(status_code=404, detail="Submission not found")
    a = await _get(s["assignmentId"], member)
    await _staff(a["courseId"], member)
    if body.evaluation == "Evaluated" and (body.marks is None or body.marks < 0 or body.marks > a["maxMarks"]):
        raise HTTPException(status_code=422, detail=f"Marks must be between 0 and {a['maxMarks']:g}.")
    if body.evaluation == "Resubmission Required":
        if not a["allowResubmission"]:
            raise HTTPException(status_code=409, detail="Resubmission is disabled for this assignment.")
        if not body.feedback.strip():
            raise HTTPException(status_code=422, detail="Add feedback explaining what to resubmit.")
    upd = {"evaluation": body.evaluation, "marks": body.marks, "feedback": body.feedback.strip(), "evaluatedAt": now_iso(), "evaluatedBy": member["id"]}
    await db.assignment_submissions.update_one({**org_scope(member), "id": sid}, {"$set": upd})
    await audit(member, "Assignment evaluated", "assignment", a["id"], a["title"], f"{body.evaluation}{f' · {body.marks:g}' if body.marks is not None else ''}", request)
    return _out({**s, **upd})


# ---------------------------------------------------------------- one-time migration

@router.post("/assignments/import", response_model=List[AssignmentIn])
async def import_assignments(body: ImportIn, request: Request, member: dict = Depends(require_perm("exams.manage", "courses.manage"))):
    """This browser's assignments + submissions, once per organization; ids kept, server records never overwritten.
    Old attachments were only file names in the browser, so they're imported as names without a stored file."""
    res = await db.organizations.update_one({"id": member["org_id"], "assignments_imported": {"$ne": True}}, {"$set": {"assignments_imported": True}})
    if res.matched_count:
        courses = set(await db.courses.distinct("id", org_scope(member)))
        users = set(await db.users.distinct("id", org_scope(member)))
        ids = set()
        for a in body.assignments:
            if a.id and a.courseId in courses:
                ids.add(a.id)
                await db.assignments.update_one({**org_scope(member), "id": a.id}, {"$setOnInsert": {**a.model_dump(), **org_scope(member), "created_at": now_iso()}}, upsert=True)
        n = 0
        for s in body.submissions:
            if s.assignmentId in ids and s.userId in users:
                d = s.model_dump(exclude={"status"})
                r = await db.assignment_submissions.update_one({**org_scope(member), "id": s.id}, {"$setOnInsert": {**d, **org_scope(member), "created_at": now_iso()}}, upsert=True)
                n += 1 if r.upserted_id else 0
        await audit(member, "Assignments imported", "organization", member["org_id"], "", f"{len(ids)} assignments, {n} submissions", request)
    return await list_assignments(member)
