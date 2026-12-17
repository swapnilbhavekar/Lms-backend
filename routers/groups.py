"""Learner groups (models/phase1.py GroupIn/GroupOut ↔ TS LearnerGroup). Org-scoped from the
session; Training Managers assigned to an institute see and manage only their institute's groups."""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request

from lib.auth import LEARNER, TRAINING_MANAGER, audit, current_member, new_id, now_iso, org_scope, require_perm
from lib.db import db
from models.phase1 import GroupIn, GroupOut

router = APIRouter(prefix="/groups", tags=["groups"])
HIDE = {"_id": 0}


def _scope(member: dict) -> dict:
    q = org_scope(member)
    if member["role"] == TRAINING_MANAGER and member.get("institute_id"):
        q["institute_id"] = member["institute_id"]
    return q


async def _validate(body: GroupIn, member: dict, exclude_id: str | None):
    ids = list(dict.fromkeys(body.memberIds))
    if ids:
        q = {**_scope(member), "id": {"$in": ids}}
        q.pop("institute_id", None)
        if member["role"] == TRAINING_MANAGER and member.get("institute_id"):
            q["institute_id"] = member["institute_id"]  # institute admins may only group their own institute's people
        if await db.users.count_documents(q) != len(ids):
            raise HTTPException(status_code=422, detail="Some selected members aren't available in your organization or institute.")
    if await db.groups.find_one({**_scope(member), "name": body.name.strip(), "id": {"$ne": exclude_id}}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="A group with this name already exists.")
    return ids


@router.get("", response_model=List[GroupOut])
async def list_groups(member: dict = Depends(current_member)):
    q = _scope(member)
    if "groups.manage" not in member["permissions"] and "users.view" not in member["permissions"]:
        # Learners / trainers: only groups they belong to.
        q["memberIds"] = member["id"]
    docs = await db.groups.find(q, HIDE).sort("createdAt", -1).to_list(1000)
    if member["role"] == LEARNER:
        docs = [{**d, "memberIds": [member["id"]]} for d in docs]  # never expose other learners
    return docs


@router.post("", response_model=GroupOut, status_code=201)
async def create_group(body: GroupIn, request: Request, member: dict = Depends(require_perm("groups.manage"))):
    ids = await _validate(body, member, None)
    doc = {"id": new_id("grp"), "name": body.name.strip(), "description": body.description.strip(), "memberIds": ids, "createdAt": now_iso(),
           "org_id": member["org_id"], "institute_id": member.get("institute_id") if member["role"] == TRAINING_MANAGER else None,
           "created_at": now_iso(), "updated_at": now_iso(), "created_by": member["id"], "updated_by": member["id"]}
    await db.groups.insert_one(dict(doc))
    await audit(member, "Group created", "group", doc["id"], doc["name"], f"{len(ids)} members", request)
    return doc


@router.put("/{group_id}", response_model=GroupOut)
async def update_group(group_id: str, body: GroupIn, request: Request, member: dict = Depends(require_perm("groups.manage"))):
    old = await db.groups.find_one({"id": group_id, **_scope(member)}, HIDE)
    if not old:
        raise HTTPException(status_code=404, detail="Group not found")
    ids = await _validate(body, member, group_id)
    changes = {"name": body.name.strip(), "description": body.description.strip(), "memberIds": ids, "updated_at": now_iso(), "updated_by": member["id"]}
    await db.groups.update_one({"id": group_id}, {"$set": changes})
    await audit(member, "Group updated", "group", group_id, changes["name"], f"{len(ids)} members", request)
    return {**old, **changes}


@router.delete("/{group_id}", status_code=204)
async def delete_group(group_id: str, request: Request, member: dict = Depends(require_perm("groups.manage"))):
    old = await db.groups.find_one({"id": group_id, **_scope(member)}, {"_id": 0, "name": 1})
    if not old:
        raise HTTPException(status_code=404, detail="Group not found")
    await db.groups.delete_one({"id": group_id, **_scope(member)})  # explicit admin action, single record
    await audit(member, "Group deleted", "group", group_id, old["name"], request=request)
