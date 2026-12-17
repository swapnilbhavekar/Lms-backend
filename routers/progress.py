"""Phase 7A — lesson completion (`lesson_progress`, one doc per org+learner+course+lesson) and course progress.

Course progress = completed / total lessons, where lessons are the course's learner-visible lessons
(live items of `course_content`; legacy `courses.curriculum` when no content tree exists). A lesson counts as
completed when the learner marked it complete, or when every video mapped to it is completed in `video_progress`.
The learner's open course enrollment gets the same percentage in `enrollments.progress` (state is never changed here).
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from lib.auth import LEARNER, audit, current_member, institute_scope, now_iso, org_scope
from lib.course_access import ACCESS_STATES, can_manage, is_enrolled, load_course
from lib.db import db
from models.progress import CourseProgressOut, LessonCompleteIn, ProgressImportIn, ProgressImportOut, ProgressSummaryOut
from routers.content import _learner_view

router = APIRouter(prefix="/progress", tags=["progress"])


async def _course_lessons(org: dict, course_id: str) -> list[dict]:
    doc = await db.course_content.find_one({**org, "courseId": course_id}, {"_id": 0, "modules": 1})
    if doc is not None:
        return [{"id": l["id"], "title": l.get("title", ""), "prerequisiteIds": l.get("prerequisiteIds") or []}
                for m in _learner_view(doc.get("modules", [])) for c in m["chapters"] for l in c["lessons"]]
    course = await db.courses.find_one({**org, "id": course_id}, {"_id": 0, "curriculum": 1}) or {}
    return [{"id": l["id"], "title": l.get("title", "")} for m in course.get("curriculum") or [] for l in m.get("lessons", []) if l.get("id")]


async def _progress(org: dict, user: dict, course: dict, with_lessons: bool = True) -> dict:
    lessons = await _course_lessons(org, course["id"])
    ids = [l["id"] for l in lessons]
    rows = {r["lessonId"]: r for r in await db.lesson_progress.find(
        {**org, "userId": user["id"], "courseId": course["id"], "lessonId": {"$in": ids}}, {"_id": 0}).to_list(len(ids) or 1)}
    videos = await db.videos.find({**org, "courseId": course["id"], "lessonId": {"$in": ids}, "deleted": {"$ne": True}},
                                  {"_id": 0, "id": 1, "lessonId": 1}).to_list(5000)
    watched = await db.video_progress.find({**org, "userId": user["id"], "videoId": {"$in": [v["id"] for v in videos]}},
                                           {"_id": 0, "videoId": 1, "completed": 1, "lastWatchedAt": 1}).to_list(len(videos) or 1)
    done_videos = {w["videoId"] for w in watched if w.get("completed")}
    by_lesson: dict[str, list[str]] = {}
    for v in videos:
        by_lesson.setdefault(v["lessonId"], []).append(v["id"])

    out, completed = [], 0
    for l in lessons:
        r = rows.get(l["id"], {})
        manual = bool(r.get("completed"))
        vids = by_lesson.get(l["id"], [])
        video_done = bool(vids) and all(v in done_videos for v in vids)
        if manual or video_done:
            completed += 1
        out.append({"lessonId": l["id"], "title": l["title"], "completed": manual or video_done, "manualCompleted": manual, "videoCompleted": video_done,
                    "completedAt": r.get("completedAt") if manual else None, "source": r.get("source") if manual else None})
    stamps = [r.get("updated_at") for r in rows.values()] + [w.get("lastWatchedAt") for w in watched]
    total = len(lessons)
    res = {"courseId": course["id"], "courseName": course.get("name", ""), "userId": user["id"], "userName": user.get("name", ""),
           "totalLessons": total, "completedLessons": completed, "percent": round(completed * 100 / total) if total else 0,
           "lastActivityAt": max([s for s in stamps if s], default=None)}
    if with_lessons:
        res["lessons"] = out
    return res


async def _sync_enrollment(org: dict, user_id: str, course_id: str, percent: int):
    """Mirror the computed percentage onto the learner's open enrollment (Approved only; Completed stays 100)."""
    await db.enrollments.update_many({**org, "userId": user_id, "targetType": "course", "targetId": course_id, "state": "Approved"},
                                     {"$set": {"progress": percent}})


def _can_view_others(course: dict, member: dict) -> bool:
    return can_manage(course, member) or "reports.view" in member["permissions"]


async def _target_user(member: dict, course: dict, user_id: Optional[str]) -> dict:
    if not user_id or user_id == member["id"]:
        if member["role"] == LEARNER and not await is_enrolled(course["id"], member):
            raise HTTPException(status_code=403, detail="Enroll in this course to track your progress.")
        return member
    if not _can_view_others(course, member):
        raise HTTPException(status_code=403, detail="You can only view your own progress.")
    user = await db.users.find_one({**institute_scope(member), "id": user_id}, {"_id": 0, "id": 1, "name": 1})
    if not user:
        raise HTTPException(status_code=404, detail="Learner not found")
    return user


@router.get("/me", response_model=List[ProgressSummaryOut])
async def my_progress(member: dict = Depends(current_member)):
    """Progress for every course the signed-in user is enrolled in (Approved/Completed)."""
    org = org_scope(member)
    course_ids = await db.enrollments.distinct("targetId", {**org, "userId": member["id"], "targetType": "course", "state": {"$in": ACCESS_STATES}})
    courses = await db.courses.find({**org, "id": {"$in": course_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(course_ids) or 1)
    return [await _progress(org, member, c, with_lessons=False) for c in courses]


@router.get("/courses/{course_id}", response_model=CourseProgressOut)
async def course_progress(course_id: str, user_id: Optional[str] = Query(default=None), member: dict = Depends(current_member)):
    """Own progress (learners must be enrolled); staff with course rights or reports.view may pass user_id."""
    course = await load_course(course_id, member)
    return await _progress(org_scope(member), await _target_user(member, course, user_id), course)


@router.get("/courses/{course_id}/learners", response_model=List[ProgressSummaryOut])
async def course_learners_progress(course_id: str, member: dict = Depends(current_member)):
    """Every enrolled learner's progress — admins/managers with courses.manage, the course's trainers, or reports.view.
    Training Managers assigned to an institute see only that institute's learners."""
    course = await load_course(course_id, member)
    if not _can_view_others(course, member):
        raise HTTPException(status_code=403, detail="Only course staff can view learner progress.")
    org = org_scope(member)
    user_ids = await db.enrollments.distinct("userId", {**org, "targetType": "course", "targetId": course_id, "state": {"$in": ACCESS_STATES}})
    users = await db.users.find({**institute_scope(member), "id": {"$in": user_ids}}, {"_id": 0, "id": 1, "name": 1}).sort("name", 1).to_list(len(user_ids) or 1)
    return [await _progress(org, u, course, with_lessons=False) for u in users]


@router.put("/courses/{course_id}/lessons/{lesson_id}", response_model=CourseProgressOut)
async def set_lesson_completion(course_id: str, lesson_id: str, body: LessonCompleteIn, request: Request, member: dict = Depends(current_member)):
    """Mark/unmark a lesson for the signed-in learner only (user id from the session, never the request)."""
    if member["role"] != LEARNER:
        raise HTTPException(status_code=403, detail="Only learners record lesson completion.")
    course = await load_course(course_id, member)
    if not await is_enrolled(course_id, member):
        raise HTTPException(status_code=403, detail="Enroll in this course to track your progress.")
    org = org_scope(member)
    lesson = next((l for l in await _course_lessons(org, course_id) if l["id"] == lesson_id), None)
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found in this course.")
    if body.completed and lesson.get("prerequisiteIds"):
        done = {x["lessonId"] for x in (await _progress(org, member, course))["lessons"] if x["completed"]}
        if any(p not in done for p in lesson["prerequisiteIds"]):
            raise HTTPException(status_code=409, detail="Complete the prerequisite lessons first.")
    at = now_iso()
    key = {**org, "userId": member["id"], "courseId": course_id, "lessonId": lesson_id}
    old = await db.lesson_progress.find_one(key, {"_id": 0, "completed": 1, "completedAt": 1}) or {}
    update: dict = {"completed": body.completed, "updated_at": at}
    if body.completed:
        update.update({"completedAt": old.get("completedAt") if old.get("completed") else at, "source": "manual"})
    await db.lesson_progress.update_one(key, {"$set": update, "$setOnInsert": {"created_at": at}}, upsert=True)
    result = await _progress(org, member, course)
    await _sync_enrollment(org, member["id"], course_id, result["percent"])
    if bool(old.get("completed")) != body.completed:
        await audit(member, "Lesson completed" if body.completed else "Lesson marked incomplete", "course", course_id, course.get("name", ""), lesson_id, request)
    return result


@router.post("/import", response_model=ProgressImportOut)
async def import_progress(body: ProgressImportIn, request: Request, member: dict = Depends(current_member)):
    """Moves the signed-in learner's browser `completedLessons` to the server. Only lessons of courses they're enrolled in
    are kept, and only lessons with no server record at all are filled — existing records (including lessons the learner
    later marked incomplete) are never overwritten, so calling it again is safe (e.g. after a course's content moves
    to the server and gains lessons)."""
    if member["role"] != LEARNER:
        raise HTTPException(status_code=403, detail="Only learners have lesson progress to import.")
    org = org_scope(member)
    course_ids = await db.enrollments.distinct("targetId", {**org, "userId": member["id"], "targetType": "course", "state": {"$in": ACCESS_STATES}})
    courses = await db.courses.find({**org, "id": {"$in": course_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(course_ids) or 1)
    imported = 0
    wanted, at = set(body.lessonIds), now_iso()
    for c in courses:
        for lid in wanted & {l["id"] for l in await _course_lessons(org, c["id"])}:
            r = await db.lesson_progress.update_one({**org, "userId": member["id"], "courseId": c["id"], "lessonId": lid},
                                                    {"$setOnInsert": {"completed": True, "completedAt": at, "source": "import", "created_at": at, "updated_at": at}},
                                                    upsert=True)
            imported += 1 if r.upserted_id else 0
    if imported:
        await audit(member, "Lesson progress imported", "user", member["id"], member.get("name", ""), f"{imported} lessons", request)
    summaries = [await _progress(org, member, c, with_lessons=False) for c in courses]
    for s in summaries:
        await _sync_enrollment(org, member["id"], s["courseId"], s["percent"])
    return {"imported": imported, "alreadyImported": imported == 0, "courses": summaries}
