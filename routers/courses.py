"""Course catalog CRUD. A course document holds its whole curriculum (modules + lessons),
so module/lesson edits are persisted by replacing the course via PUT."""

import time
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from lib.auth import DEFAULT_ORG_ID, LEARNER, TRAINER, audit, current_member, now_iso, org_scope, require_perm
from lib.course_access import can_manage, institute_course_ids
from lib.db import db
from models.course import Course, CourseSettings, CourseTrainersIn

router = APIRouter(prefix="/courses", tags=["courses"])
# Every query is scoped to the signed-in member's organization (never taken from the request).
PROJECTION = {"_id": 0, "created": 0, "org_id": 0, "created_by": 0, "updated_by": 0, "updated_at": 0}
SEED_FLAG = "courses_seeded"
SERVER_FIELDS = {"settings", "trainerIds", "trainers"}  # never written by course POST/PUT


async def _org_trainers(member: dict) -> dict:
    return {u["id"]: u for u in await db.users.find({**org_scope(member), "role": TRAINER}, {"_id": 0, "id": 1, "name": 1, "status": 1}).to_list(2000)}


async def _with_trainers(member: dict, docs: list) -> list:
    """Resolve trainer names from user records; legacy courses (instructor name only) are mapped once to the
    trainer user with that exact name in this organization."""
    trainers = await _org_trainers(member)
    by_name = {}
    for u in trainers.values():
        by_name.setdefault(u["name"].strip().lower(), []).append(u["id"])
    for d in docs:
        if d.get("trainerIds") is None:
            match = by_name.get((d.get("instructor") or "").strip().lower(), [])
            d["trainerIds"] = match[:1] if len(match) == 1 else []
            await db.courses.update_one({**org_scope(member), "id": d["id"]}, {"$set": {"trainerIds": d["trainerIds"]}})
        d["trainers"] = [{"id": t, "name": trainers[t]["name"]} for t in d["trainerIds"] if t in trainers]
    return docs


def _learner_can_see(doc: dict, enrolled: set) -> bool:
    return doc["id"] in enrolled or (doc.get("status") == "Published" and (doc.get("settings") or {}).get("visibility", "Public") == "Public")


@router.get("", response_model=List[Course], response_model_exclude_none=True)
async def list_courses(member: dict = Depends(current_member)):
    docs = await _with_trainers(member, await db.courses.find(org_scope(member), PROJECTION).sort("created", -1).to_list(1000))
    if "courses.manage" in member["permissions"]:
        return docs
    if member["role"] == LEARNER:  # drafts/hidden courses only when the learner is already enrolled
        enrolled = set(await db.enrollments.distinct("targetId", {**org_scope(member), "userId": member["id"], "targetType": "course"}))
        allowed = await institute_course_ids(member)  # Active-institute learners: only their institute's visible courses
        return [d for d in docs if _learner_can_see(d, enrolled) and (allowed is None or d["id"] in allowed or d["id"] in enrolled)]
    if member["role"] == TRAINER:
        return [d for d in docs if d.get("status") == "Published" or member["id"] in d["trainerIds"] or d.get("instructor") == member["name"]]
    return docs


@router.post("/seed", response_model=List[Course], response_model_exclude_none=True)
async def seed_courses(courses: List[Course], member: dict = Depends(require_perm("courses.manage"))):
    """One-time seed of the sample catalog into the default organization only. Never re-seeds,
    so deleting every course doesn't bring the samples back; other organizations start empty."""
    if member["org_id"] == DEFAULT_ORG_ID and courses:
        claimed = await db.meta.update_one({"_id": SEED_FLAG}, {"$setOnInsert": {"at": time.time()}}, upsert=True)
        if claimed.upserted_id is not None and await db.courses.count_documents({}) == 0:  # first caller wins; no duplicate seeding
            now = time.time()
            await db.courses.insert_many([{**c.model_dump(exclude=SERVER_FIELDS), "org_id": DEFAULT_ORG_ID, "created": now - i, "created_by": "system"} for i, c in enumerate(courses)])
    return await list_courses(member)


def _trainer_author(member: dict) -> bool:
    """Trainers without courses.manage may author courses: their own, or ones they're assigned to."""
    return "courses.manage" not in member["permissions"] and member["role"] == TRAINER


@router.post("", response_model=Course, response_model_exclude_none=True, status_code=201)
async def create_course(course: Course, request: Request, member: dict = Depends(current_member)):
    trainer = _trainer_author(member)
    if not trainer and "courses.manage" not in member["permissions"]:
        raise HTTPException(status_code=403, detail="You don't have permission for this action.")
    if await db.courses.find_one({"id": course.id}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="A course with this id already exists")
    extra: dict = {}
    if trainer:
        if course.status == "Archived":
            raise HTTPException(status_code=422, detail="New courses start as Draft or Published.")
        # The signed-in trainer becomes the course's instructor and assigned trainer — never taken from the request.
        course = course.model_copy(update={"instructor": member["name"], "students": 0, "rating": 0, "completion": 0, "curriculum": []})
        extra = {"trainerIds": [member["id"]]}
    await db.courses.insert_one({**course.model_dump(exclude=SERVER_FIELDS), **extra, "org_id": member["org_id"], "created": time.time(), "created_by": member["id"],
                                 "updated_by": member["id"], "updated_at": now_iso()})
    await audit(member, "Course created", "course", course.id, course.name, "by trainer" if trainer else "", request=request)
    return (await _with_trainers(member, [await db.courses.find_one({"id": course.id}, PROJECTION)]))[0] if trainer else course


@router.put("/{course_id}", response_model=Course, response_model_exclude_none=True)
async def update_course(course_id: str, course: Course, member: dict = Depends(current_member)):
    if course.id != course_id:
        raise HTTPException(status_code=400, detail="Course id in body must match the URL")
    if _trainer_author(member):
        existing = await db.courses.find_one({"id": course_id, **org_scope(member)}, {"_id": 0})
        if not existing:
            raise HTTPException(status_code=404, detail="Course not found")
        if not can_manage(existing, member):
            raise HTTPException(status_code=403, detail="You can only edit courses you created or are assigned to.")
        if course.status == "Archived" and existing.get("status") != "Archived":
            raise HTTPException(status_code=403, detail="Only an administrator can archive a course.")
        # Instructor/assignment, learner stats and the legacy curriculum stay as they are for trainers.
        course = course.model_copy(update={k: existing.get(k, getattr(course, k)) for k in ("instructor", "students", "rating", "completion", "curriculum")})
    elif "courses.manage" not in member["permissions"]:
        raise HTTPException(status_code=403, detail="You don't have permission for this action.")
    result = await db.courses.update_one({"id": course_id, **org_scope(member)},
                                         {"$set": {**course.model_dump(exclude=SERVER_FIELDS), "updated_by": member["id"], "updated_at": now_iso()}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Course not found")
    return course


async def _own_course(course_id: str, member: dict) -> dict:
    doc = await db.courses.find_one({**org_scope(member), "id": course_id}, PROJECTION)
    if not doc:
        raise HTTPException(status_code=404, detail="Course not found")
    return doc


@router.put("/{course_id}/settings", response_model=CourseSettings)
async def save_settings(course_id: str, body: CourseSettings, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    doc = await _own_course(course_id, member)
    prereqs = list(dict.fromkeys(p for p in body.prerequisites if p != course_id))
    if prereqs:
        found = set(await db.courses.distinct("id", {**org_scope(member), "id": {"$in": prereqs}}))
        if missing := [p for p in prereqs if p not in found]:
            raise HTTPException(status_code=422, detail=f"Prerequisite course not found in your organization: {', '.join(missing)}")
        # Block direct cycles (A requires B while B requires A).
        cyc = await db.courses.find_one({**org_scope(member), "id": {"$in": prereqs}, "settings.prerequisites": course_id}, {"_id": 0, "name": 1})
        if cyc:
            raise HTTPException(status_code=422, detail=f"“{cyc['name']}” already requires this course — prerequisites can't be circular.")
    if body.enrollmentLimit is not None:
        seats = await db.enrollments.count_documents({**org_scope(member), "targetType": "course", "targetId": course_id, "state": {"$in": ["Pending", "Approved"]}})
        if body.enrollmentLimit < seats:
            raise HTTPException(status_code=422, detail=f"This course already has {seats} active or pending enrollments — the limit can't be lower.")
    settings = {**body.model_dump(), "prerequisites": prereqs}
    await db.courses.update_one({**org_scope(member), "id": course_id}, {"$set": {"settings": settings, "updated_by": member["id"], "updated_at": now_iso()}})
    await audit(member, "Course settings updated", "course", course_id, doc["name"], f"visibility {settings['visibility']}", request)
    return settings


@router.put("/{course_id}/trainers", response_model=Course, response_model_exclude_none=True)
async def assign_trainers(course_id: str, body: CourseTrainersIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    doc = await _own_course(course_id, member)
    trainers = await _org_trainers(member)
    ids = list(dict.fromkeys(body.trainerIds))
    kept = set(doc.get("trainerIds") or [])  # already-assigned trainers may stay even if since deactivated
    if bad := [t for t in ids if t not in trainers or (trainers[t]["status"] != "Active" and t not in kept)]:
        raise HTTPException(status_code=422, detail=f"Only active trainers of your organization can be assigned ({len(bad)} invalid).")
    names = [trainers[t]["name"] for t in ids]
    instructor = ", ".join(names) if names else "Unassigned"
    await db.courses.update_one({**org_scope(member), "id": course_id}, {"$set": {"trainerIds": ids, "instructor": instructor, "updated_by": member["id"], "updated_at": now_iso()}})
    await audit(member, "Course trainers updated", "course", course_id, doc["name"], instructor, request)
    return (await _with_trainers(member, [{**doc, "trainerIds": ids, "instructor": instructor}]))[0]


@router.delete("/{course_id}", status_code=204)
async def delete_course(course_id: str, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    doc = await db.courses.find_one({"id": course_id, **org_scope(member)}, {"_id": 0, "name": 1})
    if not doc:
        raise HTTPException(status_code=404, detail="Course not found")
    await db.courses.delete_one({"id": course_id, **org_scope(member)})  # explicit admin action, one record
    await audit(member, "Course deleted", "course", course_id, doc["name"], request=request)
    return Response(status_code=204)
