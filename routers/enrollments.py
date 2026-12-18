"""Enrollments (models/phase1.py ↔ TS EnrollmentRecord in pages/Enrollments.tsx). Org-scoped from
the session. Learners see only their own; trainers only enrollments of courses they instruct."""
import re
from datetime import date, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from lib.auth import LEARNER, TRAINER, audit, current_member, new_id, now_iso, org_scope, require_perm
from lib.dates import today_iso
from lib.course_access import institute_course_ids
from lib.notify_email import BRAND, app_url, notify_user
from lib.db import db
from models.phase1 import EnrollmentCreate, EnrollmentOut, EnrollmentResult, EnrollmentStatusIn, EnrollmentUpdate

router = APIRouter(prefix="/enrollments", tags=["enrollments"])
HIDE = {"_id": 0, "org_id": 0, "created_at": 0, "updated_at": 0, "created_by": 0, "updated_by": 0}
OPEN_STATES = ["Pending", "Approved"]
TRANSITIONS = {"Pending": {"Approved", "Rejected", "Cancelled"}, "Approved": {"Cancelled", "Completed"}}


async def _visible_scope(member: dict) -> dict:
    q = org_scope(member)
    if member["role"] == LEARNER:
        q["userId"] = member["id"]
    elif "enrollments.manage" not in member["permissions"] and "reports.view" not in member["permissions"]:
        if member["role"] != TRAINER:
            raise HTTPException(status_code=403, detail="You don't have permission for this action.")
        mine = await db.courses.distinct("id", {**org_scope(member), "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})
        q.update({"targetType": "course", "targetId": {"$in": mine}})
    return q


@router.get("", response_model=List[EnrollmentOut])
async def list_enrollments(member: dict = Depends(current_member), search: str = "", state: str = "", target_type: str = "", target_id: str = "",
                           user_id: str = "", date_from: str = "", date_to: str = "", limit: int = Query(5000, ge=1, le=10000)):
    q = await _visible_scope(member)
    if state:
        q["state"] = state
    if target_type:
        q["targetType"] = target_type
    if target_id:
        q["targetId"] = target_id
    if user_id and member["role"] != LEARNER:
        q["userId"] = user_id
    if date_from or date_to:
        q["requestedOn"] = {**({"$gte": date_from} if date_from else {}), **({"$lte": f"{date_to}T23:59:59"} if date_to else {})}
    if search:
        rx = {"$regex": re.escape(search), "$options": "i"}
        uids = await db.users.distinct("id", {**org_scope(member), "name": rx})
        cids = await db.courses.distinct("id", {**org_scope(member), "name": rx})
        q["$or"] = [{"id": rx}, {"userId": {"$in": uids}}, {"targetId": {"$in": cids}}]
    return await db.enrollments.find(q, HIDE).sort("requestedOn", -1).limit(limit).to_list(limit)


@router.get("/{enr_id}", response_model=EnrollmentOut)
async def get_enrollment(enr_id: str, member: dict = Depends(current_member)):
    doc = await db.enrollments.find_one({**await _visible_scope(member), "id": enr_id}, HIDE)
    if not doc:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    return doc


async def _check_target(body, member: dict):
    if body.targetType == "course":
        course = await db.courses.find_one({**org_scope(member), "id": body.targetId}, {"_id": 0, "status": 1, "name": 1, "settings": 1})
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")
        if course.get("status") != "Published":
            raise HTTPException(status_code=422, detail=f"“{course['name']}” is {course.get('status', 'not published')} — only published courses accept enrollments.")
        cs = course.get("settings") or {}
        if cs.get("availableUntil") and cs["availableUntil"] < today_iso():
            raise HTTPException(status_code=422, detail=f"“{course['name']}” was offered until {cs['availableUntil']} and no longer accepts enrollments.")
        if body.source == "Self" and cs.get("visibility", "Public") != "Public":
            raise HTTPException(status_code=403, detail=f"“{course['name']}” is {cs['visibility'].lower()} — an administrator must enroll learners.")
        return course["name"], cs
    return body.targetId, {}  # learning paths are still browser data (later phase); id kept as-is


@router.post("", response_model=EnrollmentResult, status_code=201)
async def create_enrollments(body: EnrollmentCreate, request: Request, member: dict = Depends(current_member)):
    if "enrollments.manage" not in member["permissions"]:
        # Learner self-enrollment through the same rules: only themselves, only a course, source Self.
        # Identity and dates come from the session/server — never from the request body.
        if member["role"] != LEARNER or body.source != "Self" or body.targetType != "course":
            raise HTTPException(status_code=403, detail="You don't have permission for this action.")
        today = today_iso()
        body = body.model_copy(update={"userIds": [member["id"]], "groupId": None, "approval": False, "startDate": today,
                                       "endDate": (date.fromisoformat(today) + timedelta(days=365)).isoformat()})
    if body.endDate < body.startDate:
        raise HTTPException(status_code=422, detail="End date must be on or after the start date.")
    name, cs = await _check_target(body, member)
    approval = body.approval
    if body.source == "Self" and body.targetType == "course":
        # Course self-enrollment settings (/api/enrollment-settings) are enforced here, not trusted from the request.
        # No saved setting → the page's default: open on published courses, approval for Advanced courses.
        s = await db.enrollment_settings.find_one({**org_scope(member), "courseId": body.targetId}, {"_id": 0, "selfEnroll": 1, "approval": 1})
        if s is None:
            c = await db.courses.find_one({**org_scope(member), "id": body.targetId}, {"_id": 0, "status": 1, "difficulty": 1}) or {}
            s = {"selfEnroll": c.get("status") == "Published", "approval": c.get("difficulty") == "Advanced"}
        if not s["selfEnroll"]:
            raise HTTPException(status_code=403, detail=f"Self-enrollment is turned off for “{name}”.")
        allowed = await institute_course_ids(member)  # Active-institute learners: only courses visible for their institute
        if allowed is not None and body.targetId not in allowed:
            raise HTTPException(status_code=403, detail=f"“{name}” isn't available through your institute.")
        approval = bool(s["approval"])
    ids = list(dict.fromkeys(body.userIds))
    end_date = body.endDate
    if cs.get("validityDays"):  # access window can't exceed the course validity
        end_date = min(end_date, (date.fromisoformat(body.startDate[:10]) + timedelta(days=cs["validityDays"])).isoformat())
    prereqs = cs.get("prerequisites") or []
    done = {}
    if prereqs:
        for r in await db.enrollments.find({**org_scope(member), "userId": {"$in": ids}, "targetType": "course", "targetId": {"$in": prereqs}, "state": "Completed"},
                                           {"_id": 0, "userId": 1, "targetId": 1}).to_list(len(ids) * len(prereqs)):
            done.setdefault(r["userId"], set()).add(r["targetId"])
    seats_left = None
    if cs.get("enrollmentLimit"):
        used = await db.enrollments.count_documents({**org_scope(member), "targetType": "course", "targetId": body.targetId, "state": {"$in": OPEN_STATES}})
        seats_left = max(cs["enrollmentLimit"] - used, 0)
    users = {u["id"]: u for u in await db.users.find({**org_scope(member), "id": {"$in": ids}}, {"_id": 0, "id": 1, "role": 1, "status": 1, "name": 1}).to_list(len(ids) or 1)}
    taken = set(await db.enrollments.distinct("userId", {**org_scope(member), "userId": {"$in": ids}, "targetType": body.targetType,
                                                          "targetId": body.targetId, "state": {"$in": OPEN_STATES}}))
    at, created, skipped = now_iso(), [], []
    label = body.source.lower()
    for uid in ids:
        u = users.get(uid)
        reason = ("User not found in your organization" if not u else "Only learner accounts can be enrolled" if u["role"] != LEARNER
                  else "Account is not active" if u["status"] != "Active" else "Already has an active or pending enrollment" if uid in taken
                  else "Prerequisite courses not completed" if any(p not in done.get(uid, set()) for p in prereqs)
                  else "Course is full — no seats left" if seats_left is not None and seats_left <= 0 else None)
        if reason:
            skipped.append({"userId": uid, "reason": reason})
            continue
        if seats_left is not None:
            seats_left -= 1
        created.append({
            "id": new_id("ENR"), "userId": uid, "targetType": body.targetType, "targetId": body.targetId, "source": body.source,
            "groupId": body.groupId, "startDate": body.startDate, "endDate": end_date, "state": "Pending" if approval else "Approved",
            "progress": 0, "requestedOn": at,
            "history": [{"at": at, "action": f"Enrollment requested ({label}) — awaiting approval" if approval else f"Enrolled ({label})", "by": member["name"]}],
            "org_id": member["org_id"], "created_at": at, "updated_at": at, "created_by": member["id"], "updated_by": member["id"],
        })
    if created:
        await db.enrollments.insert_many([dict(c) for c in created])
        await audit(member, "Enrollments created", "enrollment", created[0]["id"], name, f"{len(created)} {body.source.lower()}, {len(skipped)} skipped", request)
    return {"created": [{k: v for k, v in c.items() if k not in HIDE} for c in created], "skipped": skipped}


@router.put("/{enr_id}", response_model=EnrollmentOut)
async def update_enrollment(enr_id: str, body: EnrollmentUpdate, request: Request, member: dict = Depends(require_perm("enrollments.manage"))):
    old = await db.enrollments.find_one({**org_scope(member), "id": enr_id}, HIDE)
    if not old:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    changes = body.model_dump(exclude_none=True)
    if changes.get("endDate", old["endDate"]) < changes.get("startDate", old["startDate"]):
        raise HTTPException(status_code=422, detail="End date must be on or after the start date.")
    entry = {"at": now_iso(), "action": "Enrollment details updated", "note": ", ".join(sorted(changes)) or None, "by": member["name"]}
    await db.enrollments.update_one({"id": enr_id}, {"$set": {**changes, "updated_at": now_iso(), "updated_by": member["id"]}, "$push": {"history": entry}})
    await audit(member, "Enrollment updated", "enrollment", enr_id, enr_id, ", ".join(sorted(changes)), request)
    return {**old, **changes, "history": [*old["history"], entry]}


@router.post("/{enr_id}/status", response_model=EnrollmentOut)
async def change_status(enr_id: str, body: EnrollmentStatusIn, request: Request, member: dict = Depends(require_perm("enrollments.manage"))):
    old = await db.enrollments.find_one({**org_scope(member), "id": enr_id}, HIDE)
    if not old:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    if body.state not in TRANSITIONS.get(old["state"], set()):
        raise HTTPException(status_code=409, detail=f"A {old['state'].lower()} enrollment can't be changed to {body.state.lower()}.")
    action = {"Approved": "Request approved", "Rejected": "Request rejected", "Cancelled": "Enrollment cancelled", "Completed": "Marked completed"}[body.state]
    entry = {"at": now_iso(), "action": action, "note": (body.note or "").strip() or None, "by": member["name"]}
    extra = {"progress": 100} if body.state == "Completed" else {}
    # Guarded on the current state so two admins acting at once can't both apply a transition.
    res = await db.enrollments.update_one({"id": enr_id, "state": old["state"]},
                                          {"$set": {"state": body.state, **extra, "updated_at": now_iso(), "updated_by": member["id"]}, "$push": {"history": entry}})
    if res.matched_count == 0:
        raise HTTPException(status_code=409, detail="This enrollment was just changed by someone else — refresh and try again.")
    await audit(member, action, "enrollment", enr_id, enr_id, entry["note"] or "", request)
    if body.state in ("Approved", "Rejected"):  # only after the guarded transition succeeded
        coll, field = (db.courses, "name") if old.get("targetType", "course") == "course" else (db.learning_paths, "title")
        target = (await coll.find_one({**org_scope(member), "id": old["targetId"]}, {"_id": 0, field: 1}) or {}).get(field, "")
        approved = body.state == "Approved"
        await notify_user(org_scope(member), old["userId"], key=f"enrollment-{enr_id}-{body.state}",
                          subject=f"Enrollment {'approved' if approved else 'not approved'}: {target}"[:150],
                          heading="Your enrollment was approved" if approved else "Your enrollment request wasn't approved",
                          intro=("You can now start learning." if approved else "Your enrollment request was reviewed and not approved."),
                          details=[("Enrollment", target), ("Status", body.state), ("Note", entry["note"] or "")],
                          cta_label="Open my enrollments", url=app_url(request, "/dashboard/learner/enrollments"))


@router.post("/import", response_model=List[EnrollmentOut])
async def import_existing(rows: List[EnrollmentOut], request: Request, member: dict = Depends(require_perm("enrollments.manage"))):
    """One-time move of the enrollment records this organization kept in the browser (ids preserved).
    Runs once per organization; later calls only return the server list."""
    claimed = await db.meta.update_one({"_id": f"enrollments_imported:{member['org_id']}"}, {"$setOnInsert": {"at": now_iso()}}, upsert=True)
    if claimed.upserted_id is not None and rows:
        valid_users = set(await db.users.distinct("id", org_scope(member)))
        existing = set(await db.enrollments.distinct("id", {"id": {"$in": [r.id for r in rows]}}))
        docs = [{**r.model_dump(), "org_id": member["org_id"], "created_at": now_iso(), "updated_at": now_iso(), "created_by": member["id"], "updated_by": member["id"]}
                for r in rows if r.userId in valid_users and r.id not in existing]
        if docs:
            await db.enrollments.insert_many(docs)
        await audit(member, "Enrollments imported", "enrollment", None, f"{len(docs)} records", "from browser storage", request)
    return await list_enrollments(member, limit=5000)
