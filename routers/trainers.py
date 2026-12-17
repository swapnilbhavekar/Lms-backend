"""Trainer profiles: extra profile fields + availability/time slots (collection `trainer_profiles`, org-scoped).

Profile ids keep the existing `trn-…` ids that live sessions reference via `trainerId`. Name/email/phone come from the
linked user account (User Management) when `userId` is set. Course assignment stays on PUT /api/courses/{id}/trainers.
Access: read — staff (not learners); write — `users.manage`. Training Managers bound to an institute only see/edit
profiles linked to users of their institute.
"""
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from lib.auth import LEARNER, TRAINER, audit, current_member, institute_scope, new_id, now_iso, org_scope, require_perm
from lib.db import db
from models.trainers import TrainerImportIn, TrainerProfileIn, TrainerProfileOut, TrainerSelfIn

router = APIRouter(prefix="/trainer-profiles", tags=["trainers"])
PROJ = {"_id": 0, "org_id": 0, "updated_by": 0, "deleted": 0}


async def _scope(member: dict) -> dict:
    q = {**org_scope(member), "deleted": {"$ne": True}}
    if institute_scope(member).get("institute_id"):
        q["userId"] = {"$in": await db.users.distinct("id", institute_scope(member))}
    return q


def _can_see_contacts(member: dict) -> bool:
    """Contact details follow the existing user-management permissions (same people who can view users' details)."""
    return bool({"users.view", "users.manage"} & set(member["permissions"]))


async def _overlay(profiles: list[dict], member: dict) -> list[dict]:
    ids = [p["userId"] for p in profiles if p.get("userId")]
    users = {u["id"]: u async for u in db.users.find({**org_scope(member), "id": {"$in": ids}}, {"_id": 0, "id": 1, "name": 1, "email": 1, "phone": 1})}
    for p in profiles:
        u = users.get(p.get("userId", ""))
        if u:
            p.update({k: u.get(k) or p.get(k, "") for k in ("name", "email", "phone")})
        if not _can_see_contacts(member) and p.get("userId") != member["id"]:
            p.update({"email": "", "phone": ""})  # other trainers' contact details are hidden
    return profiles


async def _check_user(member: dict, user_id: str, exclude_id: str | None = None):
    if not user_id:
        return
    if not await db.users.find_one({**institute_scope(member), "id": user_id}, {"_id": 1}):
        raise HTTPException(status_code=400, detail="Linked user account not found.")
    dup = {**org_scope(member), "userId": user_id, "deleted": {"$ne": True}}
    if exclude_id:
        dup["id"] = {"$ne": exclude_id}
    if await db.trainer_profiles.find_one(dup, {"_id": 1}):
        raise HTTPException(status_code=409, detail="A trainer profile already exists for this user.")


@router.get("", response_model=list[TrainerProfileOut])
async def list_profiles(member: dict = Depends(current_member)):
    if member["role"] == LEARNER:
        raise HTTPException(status_code=403, detail="Not available for learners.")
    return await _overlay(await db.trainer_profiles.find(await _scope(member), PROJ).sort("name", 1).to_list(1000), member)


@router.post("", response_model=TrainerProfileOut, status_code=201)
async def create_profile(body: TrainerProfileIn, request: Request, member: dict = Depends(require_perm("users.manage"))):
    if not body.userId:
        raise HTTPException(status_code=400, detail="Select an existing trainer user account.")
    await _check_user(member, body.userId)
    doc = {**body.model_dump(), "id": new_id("trn"), "updatedAt": now_iso(), **org_scope(member), "updated_by": member["id"]}
    await db.trainer_profiles.insert_one(doc)
    await audit(member, "Trainer profile created", "trainer", doc["id"], body.name, "", request)
    return (await _overlay([{k: v for k, v in doc.items() if k not in PROJ}], member))[0]


@router.put("/me", response_model=TrainerProfileOut)
async def update_own_profile(body: TrainerSelfIn, request: Request, member: dict = Depends(current_member)):
    """Trainer self-service: the profile is resolved from the authenticated account (linked userId), never from a
    browser-supplied id. Only TrainerSelfIn fields are written; everything admin-managed is left untouched."""
    if member["role"] != TRAINER:
        raise HTTPException(status_code=403, detail="Only trainers can edit their own trainer profile.")
    q = {**org_scope(member), "userId": member["id"], "deleted": {"$ne": True}}
    own = await db.trainer_profiles.find_one(q, {"_id": 0, "id": 1, "name": 1})
    if not own:
        raise HTTPException(status_code=404, detail="No trainer profile is linked to your account yet.")
    days = sorted({d for d in body.weeklyDays if 0 <= d <= 6})
    for x in body.slots:
        if x.end <= x.start:
            raise HTTPException(status_code=400, detail="Each time slot needs an end time after its start time.")
    slots = [x.model_dump() for x in body.slots if x.day in days]
    upd = {**body.model_dump(exclude={"weeklyDays", "slots"}), "weeklyDays": days, "slots": slots, "updatedAt": now_iso(), "updated_by": member["id"]}
    await db.trainer_profiles.update_one(q, {"$set": upd})
    await audit(member, "Trainer updated own profile", "trainer", own["id"], own.get("name", ""), "", request)
    return (await _overlay([await db.trainer_profiles.find_one(q, PROJ)], member))[0]


@router.put("/{profile_id}", response_model=TrainerProfileOut)
async def update_profile(profile_id: str, body: TrainerProfileIn, request: Request, member: dict = Depends(require_perm("users.manage"))):
    q = {**await _scope(member), "id": profile_id}
    if not await db.trainer_profiles.find_one(q, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Trainer profile not found")
    await _check_user(member, body.userId, profile_id)
    await db.trainer_profiles.update_one(q, {"$set": {**body.model_dump(), "updatedAt": now_iso(), "updated_by": member["id"]}})
    await audit(member, "Trainer profile updated", "trainer", profile_id, body.name, "", request)
    return (await _overlay([await db.trainer_profiles.find_one(q, PROJ)], member))[0]


@router.delete("/{profile_id}", status_code=204)
async def delete_profile(profile_id: str, request: Request, member: dict = Depends(require_perm("users.manage"))):
    q = {**await _scope(member), "id": profile_id}
    p = await db.trainer_profiles.find_one(q, {"_id": 0})
    if not p:
        raise HTTPException(status_code=404, detail="Trainer profile not found")
    org = org_scope(member)
    if await db.live_sessions.find_one({**org, "trainerId": profile_id, "deleted": {"$ne": True}}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="This trainer has live sessions — set them Inactive instead.")
    assigned = [{"instructor": p["name"], "trainerIds": {"$in": [None, []]}}]
    if p.get("userId"):
        assigned.append({"trainerIds": p["userId"]})
    if await db.courses.find_one({**org, "$or": assigned}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="Remove this trainer's course assignments first.")
    await db.trainer_profiles.update_one(q, {"$set": {"deleted": True, "updatedAt": now_iso(), "updated_by": member["id"]}})  # soft delete
    await audit(member, "Trainer profile removed", "trainer", profile_id, p["name"], "", request)
    return Response(status_code=204)


@router.post("/import", response_model=list[TrainerProfileOut])
async def import_profiles(body: TrainerImportIn, request: Request, member: dict = Depends(require_perm("users.manage"))):
    """One-time move of this browser's trainer directory (once per org; ids kept so live sessions still resolve)."""
    org = org_scope(member)
    if (await db.organizations.update_one({"id": member["org_id"], "trainer_profiles_imported": {"$ne": True}}, {"$set": {"trainer_profiles_imported": True}})).matched_count:
        users = set(await db.users.distinct("id", org))
        seen: set[str] = set()
        for p in body.profiles:
            uid = p.userId if p.userId in users and p.userId not in seen else ""
            seen.add(uid)
            doc = {**p.model_dump(), "userId": uid, "updatedAt": p.updatedAt or now_iso()}
            await db.trainer_profiles.update_one({**org, "id": p.id}, {"$setOnInsert": doc}, upsert=True)
        await audit(member, "Trainer profiles imported", "organization", member["org_id"], "", f"{len(body.profiles)} profiles", request)
    return await list_profiles(member)
