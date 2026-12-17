"""Organizations and institutes. Org-owned records are always filtered by the session's org;
only a Super Admin may list/create/edit other organizations (audited as privileged)."""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request

from lib.auth import LEARNER, SUPER_ADMIN, TRAINING_MANAGER, audit, current_member, institute_scope, new_id, now_iso, org_scope, require_perm
from lib.db import db
from models.phase1 import InstituteIn, InstituteOut, OrgIn, OrgOut, OrgUpdate

router = APIRouter(tags=["organizations"])
HIDE = {"_id": 0}
MAX_SETTINGS_BYTES = 4_000_000  # logo data URLs live inside settings until file storage arrives


def _super(member: dict):
    if member["role"] != SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only a Super Admin can manage other organizations.")


async def _apply_org_update(org_id: str, body: OrgUpdate, member: dict, request: Request) -> dict:
    org = await db.organizations.find_one({"id": org_id}, HIDE)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    changes = body.model_dump(exclude_none=True)
    if "settings" in changes and len(str(changes["settings"])) > MAX_SETTINGS_BYTES:
        raise HTTPException(status_code=413, detail="Settings are too large — use a smaller logo (max 2 MB).")
    profile_name = ((changes.get("settings") or {}).get("profile") or {}).get("name")
    if profile_name and "name" not in changes:
        changes["name"] = profile_name
    await db.organizations.update_one({"id": org_id}, {"$set": {**changes, "updated_at": now_iso(), "updated_by": member["id"]}})
    await audit(member, "Organization updated", "organization", org_id, changes.get("name", org["name"]), ", ".join(sorted(changes)), request, org_id=org_id)
    return {**org, **changes}


@router.get("/organizations/current", response_model=OrgOut)
async def current_org(member: dict = Depends(current_member)):
    org = await db.organizations.find_one({"id": member["org_id"]}, HIDE)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    if "settings.manage" not in member["permissions"]:
        # Non-admins get branding/profile only (no admin roster or email templates).
        s = org.get("settings") or {}
        org["settings"] = {"profile": s.get("profile", {}), "branding": s.get("branding", {}), "status": s.get("status")}
    return org


@router.put("/organizations/current", response_model=OrgOut)
async def update_current_org(body: OrgUpdate, request: Request, member: dict = Depends(require_perm("settings.manage"))):
    return await _apply_org_update(member["org_id"], body, member, request)


@router.get("/organizations", response_model=List[OrgOut])
async def list_orgs(member: dict = Depends(current_member)):
    _super(member)
    docs = await db.organizations.find({}, {"_id": 0, "settings": 0}).sort("created_at", 1).to_list(500)
    return docs


@router.post("/organizations", response_model=OrgOut, status_code=201)
async def create_org(body: OrgIn, request: Request, member: dict = Depends(current_member)):
    _super(member)
    if await db.organizations.find_one({"name": body.name}):
        raise HTTPException(status_code=409, detail="An organization with this name already exists.")
    doc = {**body.model_dump(), "id": new_id("org"), "settings": {}, "created_at": now_iso(), "updated_at": now_iso(),
           "created_by": member["id"], "updated_by": member["id"]}
    await db.organizations.insert_one(dict(doc))
    await audit(member, "Organization created", "organization", doc["id"], doc["name"], body.type, request, org_id=doc["id"])
    return doc


@router.put("/organizations/{org_id}", response_model=OrgOut)
async def update_org(org_id: str, body: OrgUpdate, request: Request, member: dict = Depends(current_member)):
    if org_id != member["org_id"]:
        _super(member)
    elif "settings.manage" not in member["permissions"]:
        raise HTTPException(status_code=403, detail="You don't have permission for this action.")
    return await _apply_org_update(org_id, body, member, request)


# ---------------------------------------------------------------- institutes
async def _validate_members(inst: InstituteIn, member: dict, exclude_id: str | None):
    ids = set(inst.adminUserIds) | set(inst.learnerIds)
    if ids and await db.users.count_documents({"id": {"$in": list(ids)}, **org_scope(member)}) != len(ids):
        raise HTTPException(status_code=422, detail="Some selected users don't belong to this organization.")
    taken = await db.institutes.find_one({**org_scope(member), "id": {"$ne": exclude_id}, "learnerIds": {"$in": inst.learnerIds}}, {"name": 1}) if inst.learnerIds else None
    if taken:
        raise HTTPException(status_code=409, detail=f"Some learners already belong to {taken['name']}.")
    course_ids = [c.courseId for c in inst.courses]
    if len(course_ids) != len(set(course_ids)):
        raise HTTPException(status_code=422, detail="A course can be assigned only once.")
    clash = await db.institutes.find_one({**org_scope(member), "id": {"$ne": exclude_id}, "$or": [{"name": inst.name}, {"code": inst.code}]}, {"_id": 1})
    if clash:
        raise HTTPException(status_code=409, detail="An institute with this name or code already exists.")


async def _sync_user_institutes(inst_id: str, member_ids: list[str], org_id: str):
    await db.users.update_many({"institute_id": inst_id, "org_id": org_id, "id": {"$nin": member_ids}}, {"$set": {"institute_id": None}})
    if member_ids:
        await db.users.update_many({"id": {"$in": member_ids}, "org_id": org_id}, {"$set": {"institute_id": inst_id}})


@router.get("/institutes", response_model=List[InstituteOut])
async def list_institutes(member: dict = Depends(current_member)):
    if member["role"] == LEARNER:
        q = {**org_scope(member), "learnerIds": member["id"], "status": "Active"}
        docs = await db.institutes.find(q, HIDE).to_list(5)
        # Learners only see their own institute and only courses visible to them.
        return [{**d, "adminUserIds": [], "learnerIds": [member["id"]], "courses": [c for c in d["courses"] if c.get("visible")]} for d in docs]
    if "users.view" not in member["permissions"]:
        raise HTTPException(status_code=403, detail="You don't have permission for this action.")
    q = institute_scope(member)
    if member["role"] == TRAINING_MANAGER and member.get("institute_id"):
        q = {**org_scope(member), "id": member["institute_id"]}
    return await db.institutes.find(q, HIDE).sort("createdAt", 1).to_list(500)


@router.post("/institutes", response_model=InstituteOut, status_code=201)
async def create_institute(body: InstituteIn, request: Request, member: dict = Depends(require_perm("settings.manage"))):
    await _validate_members(body, member, None)
    doc = {**body.model_dump(), "id": new_id("inst"), "org_id": member["org_id"], "createdAt": now_iso(), "created_at": now_iso(),
           "updated_at": now_iso(), "created_by": member["id"], "updated_by": member["id"]}
    await db.institutes.insert_one(dict(doc))
    await _sync_user_institutes(doc["id"], body.adminUserIds + body.learnerIds, member["org_id"])
    await audit(member, "Institute created", "institute", doc["id"], doc["name"], request=request)
    return doc


@router.put("/institutes/{inst_id}", response_model=InstituteOut)
async def update_institute(inst_id: str, body: InstituteIn, request: Request, member: dict = Depends(current_member)):
    old = await db.institutes.find_one({"id": inst_id, **org_scope(member)}, HIDE)
    is_own_institute_admin = member["role"] == TRAINING_MANAGER and member.get("institute_id") == inst_id
    if not old or not ("settings.manage" in member["permissions"] or is_own_institute_admin):
        raise HTTPException(status_code=404, detail="Institute not found")
    if is_own_institute_admin and "settings.manage" not in member["permissions"] and (body.status != old["status"] or set(body.adminUserIds) != set(old["adminUserIds"])):
        raise HTTPException(status_code=403, detail="Institute admins can't change status or administrators.")
    await _validate_members(body, member, inst_id)
    changes = {**body.model_dump(exclude={"id"}), "updated_at": now_iso(), "updated_by": member["id"]}
    await db.institutes.update_one({"id": inst_id}, {"$set": changes})
    await _sync_user_institutes(inst_id, body.adminUserIds + body.learnerIds, member["org_id"])
    action = ("Institute deactivated" if body.status == "Inactive" else "Institute activated") if body.status != old["status"] else "Institute updated"
    await audit(member, action, "institute", inst_id, body.name, request=request)
    return {**old, **changes}
