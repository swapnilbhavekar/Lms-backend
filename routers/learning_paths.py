"""Learning Paths & Programs — server persistence for the existing admin page (collection `learning_paths`).

One document per path (org-scoped, soft delete) holding its ordered courses, prerequisites, completion rule,
certificate settings and path enrollments — the same shape the UI already uses.
Access: read — staff with courses.view/courses.manage/enrollments.manage (learners: only Active/Archived paths they're
enrolled in, own enrollment only); build/edit/delete — courses.manage; path enrollment + progress — enrollments.manage
or courses.manage. Training Managers assigned to an institute only see/enrol learners of that institute.
"""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request

from lib.auth import LEARNER, audit, current_member, institute_scope, new_id, now_iso, org_scope, require_perm
from lib.dates import today_iso
from lib.db import db
from models.learning_paths import PathEnrollIn, PathImportIn, PathIn, PathOut, PathProgressIn

router = APIRouter(prefix="/learning-paths", tags=["learning-paths"])
HIDE = {"_id": 0, "org_id": 0, "deleted": 0, "created_at": 0, "created_by": 0, "updated_at": 0, "updated_by": 0}
LIVE = {"deleted": {"$ne": True}}
VIEW = ("courses.view", "courses.manage", "enrollments.manage")


def _can_enroll(member: dict) -> bool:
    return "enrollments.manage" in member["permissions"] or "courses.manage" in member["permissions"]


async def _visible_users(member: dict) -> set[str] | None:
    """None = every org user; otherwise the institute's users (Training Managers with an institute)."""
    scope = institute_scope(member)
    return set(await db.users.distinct("id", scope)) if scope.get("institute_id") else None


def _shape(doc: dict, member: dict, users: set[str] | None) -> dict:
    if member["role"] == LEARNER:
        doc["enrollments"] = [e for e in doc.get("enrollments", []) if e["userId"] == member["id"]]
    elif users is not None:
        doc["enrollments"] = [e for e in doc.get("enrollments", []) if e["userId"] in users]
    return doc


async def _get(path_id: str, member: dict) -> dict:
    doc = await db.learning_paths.find_one({**org_scope(member), **LIVE, "id": path_id}, HIDE)
    if not doc:
        raise HTTPException(status_code=404, detail="Learning path not found")
    return doc


async def _validate(body: PathIn, member: dict, path_id: str | None = None):
    org = org_scope(member)
    title = body.title.strip()
    if await db.learning_paths.find_one({**org, **LIVE, "id": {"$ne": path_id}, "title": {"$regex": f"^{__import__('re').escape(title)}$", "$options": "i"}}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="A learning path with this title already exists.")
    if body.thumbnail.strip() and not body.thumbnail.strip().lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="Thumbnail must be an http(s) image URL.")
    if body.endDate < body.startDate:
        raise HTTPException(status_code=422, detail="Validity end date must be on or after the start date.")
    ids = [c.courseId for c in body.courses]
    if len(ids) != len(set(ids)):
        raise HTTPException(status_code=422, detail="A course can only appear once in a path.")
    known = set(await db.courses.distinct("id", {**org, "id": {"$in": ids}, "deleted": {"$ne": True}}))
    if missing := [i for i in ids if i not in known]:
        raise HTTPException(status_code=422, detail=f"Unknown course(s): {', '.join(missing)}")
    for i, c in enumerate(body.courses):  # a prerequisite must be an earlier course in this path's sequence
        if any(p not in ids[:i] for p in c.prerequisiteIds):
            raise HTTPException(status_code=422, detail="A prerequisite must be an earlier course in the sequence.")
    optional = sum(1 for c in body.courses if not c.mandatory)
    if body.rule == "mandatory-plus-optional" and body.minOptional > optional:
        raise HTTPException(status_code=422, detail="Minimum optional courses can't exceed the number of optional courses.")


def _values(body: PathIn) -> dict:
    d = body.model_dump()
    d.update({"title": body.title.strip(), "description": body.description.strip(), "thumbnail": body.thumbnail.strip(), "certificateTitle": body.certificateTitle.strip()})
    return d


@router.get("", response_model=List[PathOut])
async def list_paths(member: dict = Depends(current_member)):
    q = {**org_scope(member), **LIVE}
    if member["role"] == LEARNER:
        q.update({"status": {"$ne": "Draft"}, "enrollments.userId": member["id"]})
    elif not any(p in member["permissions"] for p in VIEW):
        raise HTTPException(status_code=403, detail="You don't have access to learning paths.")
    users = await _visible_users(member)
    return [_shape(d, member, users) for d in await db.learning_paths.find(q, HIDE).sort("created_at", 1).to_list(1000)]


@router.post("", response_model=PathOut, status_code=201)
async def create_path(body: PathIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    await _validate(body, member)
    at = now_iso()
    doc = {**_values(body), "id": new_id("lp"), "enrollments": [], **org_scope(member), "created_at": at, "created_by": member["id"]}
    await db.learning_paths.insert_one(dict(doc))
    await audit(member, "Learning path created", "learning_path", doc["id"], doc["title"], "", request)
    return {k: v for k, v in doc.items() if k not in HIDE}


@router.put("/{path_id}", response_model=PathOut)
async def update_path(path_id: str, body: PathIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    old = await _get(path_id, member)
    await _validate(body, member, path_id)
    # Keep enrollment progress only for courses still in the path.
    ids = {c.courseId for c in body.courses}
    enrollments = [{**e, "progress": {k: v for k, v in e.get("progress", {}).items() if k in ids}} for e in old.get("enrollments", [])]
    res = await db.learning_paths.find_one_and_update({**org_scope(member), **LIVE, "id": path_id},
                                                      {"$set": {**_values(body), "enrollments": enrollments, "updated_at": now_iso(), "updated_by": member["id"]}},
                                                      projection=HIDE, return_document=True)
    await audit(member, "Learning path updated", "learning_path", path_id, res["title"], "", request)
    return _shape(res, member, await _visible_users(member))


@router.delete("/{path_id}", status_code=204)
async def delete_path(path_id: str, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    old = await _get(path_id, member)
    await db.learning_paths.update_one({**org_scope(member), "id": path_id}, {"$set": {"deleted": True, "updated_at": now_iso(), "updated_by": member["id"]}})
    await audit(member, "Learning path deleted", "learning_path", path_id, old["title"], "", request)


@router.post("/{path_id}/enrollments", response_model=PathOut)
async def enroll_in_path(path_id: str, body: PathEnrollIn, request: Request, member: dict = Depends(current_member)):
    if not _can_enroll(member):
        raise HTTPException(status_code=403, detail="You can't enrol learners in learning paths.")
    path = await _get(path_id, member)
    user = await db.users.find_one({**institute_scope(member), "id": body.userId}, {"_id": 0, "id": 1, "name": 1})
    if not user:
        raise HTTPException(status_code=404, detail="Learner not found")
    if any(e["userId"] == user["id"] for e in path.get("enrollments", [])):
        raise HTTPException(status_code=409, detail="This learner is already enrolled in the path.")
    res = await db.learning_paths.find_one_and_update(
        {**org_scope(member), **LIVE, "id": path_id, "enrollments.userId": {"$ne": user["id"]}},
        {"$push": {"enrollments": {"userId": user["id"], "enrolledOn": today_iso(), "progress": {}}}, "$set": {"updated_at": now_iso(), "updated_by": member["id"]}},
        projection=HIDE, return_document=True)
    if not res:
        raise HTTPException(status_code=409, detail="This learner is already enrolled in the path.")
    await audit(member, "Learner enrolled in learning path", "learning_path", path_id, path["title"], user["name"], request)
    return _shape(res, member, await _visible_users(member))


@router.delete("/{path_id}/enrollments/{user_id}", response_model=PathOut)
async def remove_path_enrollment(path_id: str, user_id: str, request: Request, member: dict = Depends(current_member)):
    if not _can_enroll(member):
        raise HTTPException(status_code=403, detail="You can't change learning path enrollments.")
    path = await _get(path_id, member)
    users = await _visible_users(member)
    if (users is not None and user_id not in users) or not any(e["userId"] == user_id for e in path.get("enrollments", [])):
        raise HTTPException(status_code=404, detail="Enrollment not found in this path.")
    res = await db.learning_paths.find_one_and_update({**org_scope(member), **LIVE, "id": path_id},
                                                      {"$pull": {"enrollments": {"userId": user_id}}, "$set": {"updated_at": now_iso(), "updated_by": member["id"]}},
                                                      projection=HIDE, return_document=True)
    await audit(member, "Learner removed from learning path", "learning_path", path_id, path["title"], user_id, request)
    return _shape(res, member, users)


@router.put("/{path_id}/enrollments/{user_id}/progress", response_model=PathOut)
async def set_path_progress(path_id: str, user_id: str, body: PathProgressIn, request: Request, member: dict = Depends(current_member)):
    if not _can_enroll(member):
        raise HTTPException(status_code=403, detail="You can't update learning path progress.")
    path = await _get(path_id, member)
    users = await _visible_users(member)
    if users is not None and user_id not in users:
        raise HTTPException(status_code=404, detail="Learner not found")
    pc = next((c for c in path.get("courses", []) if c["courseId"] == body.courseId), None)
    enr = next((e for e in path.get("enrollments", []) if e["userId"] == user_id), None)
    if not pc or not enr:
        raise HTTPException(status_code=404, detail="Course or enrollment not found in this path.")
    if body.value != "Pending" and any(enr.get("progress", {}).get(p, "Pending") != "Completed" for p in pc.get("prerequisiteIds", [])):
        raise HTTPException(status_code=409, detail="Complete the prerequisite courses first.")
    res = await db.learning_paths.find_one_and_update({**org_scope(member), **LIVE, "id": path_id, "enrollments.userId": user_id},
                                                      {"$set": {f"enrollments.$.progress.{body.courseId}": body.value, "updated_at": now_iso(), "updated_by": member["id"]}},
                                                      projection=HIDE, return_document=True)
    await audit(member, "Learning path progress updated", "learning_path", path_id, path["title"], f"{user_id}: {body.courseId} → {body.value}", request)
    return _shape(res, member, users)


@router.post("/import", response_model=List[PathOut])
async def import_paths(body: PathImportIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    """Moves this browser's learning paths once per organization (ids kept; never overwrites; only existing courses/users)."""
    org = org_scope(member)
    res = await db.organizations.update_one({"id": member["org_id"], "learning_paths_imported": {"$ne": True}}, {"$set": {"learning_paths_imported": True}})
    if res.matched_count:
        courses = set(await db.courses.distinct("id", {**org, "deleted": {"$ne": True}}))
        users = set(await db.users.distinct("id", org))
        at, n = now_iso(), 0
        for i, p in enumerate(body.paths):
            kept = [c for c in p.courses if c.courseId in courses]
            ids = [c.courseId for c in kept]
            pcs = [{**c.model_dump(), "prerequisiteIds": [x for x in c.prerequisiteIds if x in ids[:j]]} for j, c in enumerate(kept)]
            enr = [{**e.model_dump(), "progress": {k: v for k, v in e.progress.items() if k in ids}} for e in p.enrollments if e.userId in users]
            doc = {**p.model_dump(), "courses": pcs, "enrollments": enr, **org, "created_at": f"{at}#{i:04d}", "created_by": member["id"]}
            r = await db.learning_paths.update_one({**org, "id": p.id}, {"$setOnInsert": doc}, upsert=True)
            n += 1 if r.upserted_id else 0
        await audit(member, "Learning paths imported", "organization", member["org_id"], "", f"{n} paths", request)
    return await list_paths(member)
