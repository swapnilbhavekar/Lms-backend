"""Course categories + subcategories per organization (models/phase1.py ↔ TS CourseCategory).
A category in use by any course of the organization can't be deleted; renames cascade to its courses."""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request
from pymongo.errors import DuplicateKeyError

from lib.auth import audit, current_member, new_id, now_iso, org_scope, require_perm
from lib.db import db
from models.phase1 import CategoryIn, CategoryOut

router = APIRouter(prefix="/course-categories", tags=["course-categories"])
HIDE = {"_id": 0, "org_id": 0}
DEFAULTS = ["Fullstack Web", "Cloud & DevOps", "AI & Data Science", "UI/UX Design", "Cybersecurity"]


def _clean(body: CategoryIn) -> dict:
    subs: list[str] = []
    for s in (x.strip() for x in body.subcategories):
        if s and s.lower() not in {x.lower() for x in subs}:
            subs.append(s)
    return {"name": body.name.strip(), "subcategories": subs}


async def _ensure_seeded(org_id: str):
    """First use per organization: default categories plus any category its courses already use."""
    claimed = await db.meta.update_one({"_id": f"course_categories_seeded:{org_id}"}, {"$setOnInsert": {"at": now_iso()}}, upsert=True)
    if claimed.upserted_id is None:
        return
    used = await db.courses.distinct("category", {"org_id": org_id})
    for i, name in enumerate(dict.fromkeys([*DEFAULTS, *[u for u in used if u]])):
        try:
            await db.course_categories.insert_one({"id": new_id("cat"), "org_id": org_id, "name": name, "subcategories": [], "order": i,
                                                   "created_at": now_iso(), "updated_at": now_iso(), "created_by": "system", "updated_by": "system"})
        except DuplicateKeyError:
            pass


async def _usage(org_id: str) -> dict[str, int]:
    rows = await db.courses.aggregate([{"$match": {"org_id": org_id}}, {"$group": {"_id": "$category", "n": {"$sum": 1}}}]).to_list(500)
    return {r["_id"]: r["n"] for r in rows}


@router.get("", response_model=List[CategoryOut])
async def list_categories(member: dict = Depends(current_member)):
    await _ensure_seeded(member["org_id"])
    usage = await _usage(member["org_id"])
    docs = await db.course_categories.find(org_scope(member), HIDE).sort([("order", 1), ("created_at", 1)]).to_list(500)
    return [{**d, "courseCount": usage.get(d["name"], 0)} for d in docs]


@router.post("", response_model=CategoryOut, status_code=201)
async def create_category(body: CategoryIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    data = _clean(body)
    await _ensure_seeded(member["org_id"])
    if await db.course_categories.find_one({**org_scope(member), "name": {"$regex": f"^{__import__('re').escape(data['name'])}$", "$options": "i"}}):
        raise HTTPException(status_code=409, detail="This category already exists.")
    doc = {"id": new_id("cat"), "org_id": member["org_id"], **data, "order": await db.course_categories.count_documents(org_scope(member)),
           "created_at": now_iso(), "updated_at": now_iso(), "created_by": member["id"], "updated_by": member["id"]}
    try:
        await db.course_categories.insert_one(dict(doc))
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="This category already exists.")
    await audit(member, "Course category created", "course_category", doc["id"], doc["name"], request=request)
    return {**{k: v for k, v in doc.items() if k != "org_id"}, "courseCount": 0}


@router.put("/{cat_id}", response_model=CategoryOut)
async def update_category(cat_id: str, body: CategoryIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    old = await db.course_categories.find_one({"id": cat_id, **org_scope(member)}, HIDE)
    if not old:
        raise HTTPException(status_code=404, detail="Category not found")
    data = _clean(body)
    if data["name"].lower() != old["name"].lower() and await db.course_categories.find_one(
            {**org_scope(member), "id": {"$ne": cat_id}, "name": {"$regex": f"^{__import__('re').escape(data['name'])}$", "$options": "i"}}):
        raise HTTPException(status_code=409, detail="This category already exists.")
    await db.course_categories.update_one({"id": cat_id}, {"$set": {**data, "updated_at": now_iso(), "updated_by": member["id"]}})
    if data["name"] != old["name"]:
        await db.courses.update_many({**org_scope(member), "category": old["name"]}, {"$set": {"category": data["name"]}})
    await audit(member, "Course category updated", "course_category", cat_id, data["name"], request=request)
    usage = await _usage(member["org_id"])
    return {**old, **data, "courseCount": usage.get(data["name"], 0)}


@router.delete("/{cat_id}", status_code=204)
async def delete_category(cat_id: str, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    old = await db.course_categories.find_one({"id": cat_id, **org_scope(member)}, HIDE)
    if not old:
        raise HTTPException(status_code=404, detail="Category not found")
    used = await db.courses.count_documents({**org_scope(member), "category": old["name"]})
    if used:
        raise HTTPException(status_code=409, detail=f"“{old['name']}” is used by {used} course(s) — reassign them first.")
    await db.course_categories.delete_one({"id": cat_id, **org_scope(member)})  # explicit admin action, one unused record
    await audit(member, "Course category deleted", "course_category", cat_id, old["name"], request=request)
