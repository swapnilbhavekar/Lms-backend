"""GET /api/activity/me — the signed-in learner's own activity events from existing server records:
reopened lessons (audit_logs "Lesson marked incomplete", written by routers/progress.py) and completed videos
(video_progress.completedAt). Read-only; identity and organization always come from the session."""
from typing import List

from fastapi import APIRouter, Depends, HTTPException

from lib.auth import LEARNER, current_member, org_scope
from lib.db import db
from models.activity import LearnerActivityEventOut
from routers.progress import _course_lessons

router = APIRouter(prefix="/activity", tags=["activity"])
LIMIT = 500


@router.get("/me", response_model=List[LearnerActivityEventOut])
async def my_activity(member: dict = Depends(current_member)):
    if member["role"] != LEARNER:
        raise HTTPException(status_code=403, detail="Available to learners only.")
    org = org_scope(member)
    events: list[dict] = []

    # Reopened lessons — only this learner's own audit entries; only course/lesson ids + time are read (no IP/actor/meta).
    reopened = await db.audit_logs.find({**org, "actor_id": member["id"], "action": "Lesson marked incomplete"},
                                        {"_id": 0, "target_id": 1, "detail": 1, "at": 1}).sort("ts", -1).to_list(LIMIT)
    titles: dict[str, dict[str, str]] = {}
    for r in reopened:
        cid, lid = r.get("target_id") or "", r.get("detail") or ""
        if not cid or not lid:
            continue
        if cid not in titles:
            titles[cid] = {l["id"]: l["title"] for l in await _course_lessons(org, cid)}
        title = titles[cid].get(lid)
        if title:  # lessons no longer in the course are skipped (no invented titles)
            events.append({"kind": "lesson_reopened", "courseId": cid, "itemId": lid, "title": title, "at": r["at"]})

    # Completed videos — this learner's own progress rows with a recorded completion time (never backfilled).
    rows = await db.video_progress.find({**org, "userId": member["id"], "completed": True, "completedAt": {"$exists": True}},
                                        {"_id": 0, "videoId": 1, "completedAt": 1}).to_list(LIMIT)
    if rows:
        vids = {v["id"]: v async for v in db.videos.find({**org, "id": {"$in": [r["videoId"] for r in rows]}, "deleted": {"$ne": True}},
                                                         {"_id": 0, "id": 1, "title": 1, "courseId": 1})}
        for r in rows:
            v = vids.get(r["videoId"])
            if v:
                events.append({"kind": "video_completed", "courseId": v["courseId"], "itemId": v["id"], "title": v.get("title", ""), "at": r["completedAt"]})

    return sorted(events, key=lambda e: e["at"], reverse=True)
