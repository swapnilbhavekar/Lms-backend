"""Reports — bulk, scoped reads the Admin Reports page needs that no list endpoint provides.

Everything else on the page (enrollments, sessions, exams/attempts, assignments/submissions, videos, certificates,
learning paths) comes from those modules' existing list endpoints. Access: reports.view or courses.manage.
Training Managers assigned to an institute only get their institute's learners.
"""
from typing import Dict, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from lib.auth import current_member, institute_scope, org_scope
from lib.db import db

router = APIRouter(prefix="/reports", tags=["reports"])


class LearnerLessons(BaseModel):
    completedLessons: List[str] = Field(default_factory=list)


class ProgressDataOut(BaseModel):
    """Same shape as the frontend's ProgressData `portal` + `content` (lib/trainer.tsx SharedRecords)."""
    portal: Dict[str, LearnerLessons] = Field(default_factory=dict)
    content: Dict[str, list] = Field(default_factory=dict)


@router.get("/progress-data", response_model=ProgressDataOut)
async def progress_data(member: dict = Depends(current_member)):
    """Per-learner completed lessons (Phase 7A: manual completion, or every mapped video completed) and every
    course's content tree — the inputs of the Reports page's course-progress calculation."""
    if not {"reports.view", "courses.manage"} & set(member["permissions"]):
        raise HTTPException(status_code=403, detail="You don't have access to reports.")
    org = org_scope(member)
    scope = institute_scope(member)
    users = set(await db.users.distinct("id", scope)) if scope.get("institute_id") else None
    uq = {} if users is None else {"userId": {"$in": list(users)}}

    portal: Dict[str, set] = {}
    async for r in db.lesson_progress.find({**org, **uq, "completed": True}, {"_id": 0, "userId": 1, "lessonId": 1}):
        portal.setdefault(r["userId"], set()).add(r["lessonId"])
    by_lesson: Dict[str, list] = {}
    async for v in db.videos.find({**org, "deleted": {"$ne": True}, "lessonId": {"$nin": [None, ""]}}, {"_id": 0, "id": 1, "lessonId": 1}):
        by_lesson.setdefault(v["lessonId"], []).append(v["id"])
    if by_lesson:
        done: Dict[str, set] = {}
        async for w in db.video_progress.find({**org, **uq, "completed": True}, {"_id": 0, "userId": 1, "videoId": 1}):
            done.setdefault(w["userId"], set()).add(w["videoId"])
        for uid, vids in done.items():
            portal.setdefault(uid, set()).update(lid for lid, ids in by_lesson.items() if all(i in vids for i in ids))

    content = {d["courseId"]: d.get("modules", []) async for d in db.course_content.find(org, {"_id": 0, "courseId": 1, "modules": 1})}
    return {"portal": {uid: {"completedLessons": sorted(ls)} for uid, ls in portal.items()}, "content": content}
