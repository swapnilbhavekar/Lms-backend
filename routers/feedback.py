"""Feedback & Surveys: forms (`feedback_forms`) and learner responses (`feedback_responses`), both org-scoped.

Access: forms — readable by every member (learners need them to answer), managed with `courses.manage`.
Responses — learners submit/edit their own (one per form × course × trainer); trainers see responses for their courses
or about themselves; other staff see the organization's (institute-bound Training Managers: their institute's learners).
Hiding a review from course pages needs `courses.manage`. Trainer scores = average "overall" rating of Trainer responses.
"""
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from lib.auth import LEARNER, TRAINER, audit, current_member, institute_scope, new_id, now_iso, org_scope, require_perm
from lib.course_access import is_enrolled
from lib.db import db
from models.feedback import (AnswersIn, FeedbackFormIn, FeedbackFormOut, FeedbackImportIn, FeedbackResponseIn, FeedbackResponseOut,
                             HiddenIn, TrainerScore)

router = APIRouter(prefix="/feedback", tags=["feedback"])
PROJ = {"_id": 0, "org_id": 0, "deleted": 0, "updated_by": 0}


async def _trainer_index(member: dict) -> tuple[dict, dict]:
    """Trainer profiles of the org: profile id -> effective name (linked user's name, like GET /trainer-profiles),
    and lower-cased effective name -> [profile ids] (more than one id = ambiguous name)."""
    profs = await db.trainer_profiles.find({**org_scope(member), "deleted": {"$ne": True}}, {"_id": 0, "id": 1, "name": 1, "userId": 1}).to_list(2000)
    users = {u["id"]: u["name"] async for u in db.users.find({**org_scope(member), "id": {"$in": [p["userId"] for p in profs if p.get("userId")]}}, {"_id": 0, "id": 1, "name": 1})}
    by_id = {p["id"]: users.get(p.get("userId") or "", p.get("name", "")) for p in profs}
    by_name: dict[str, list] = {}
    for pid, n in by_id.items():
        by_name.setdefault((n or "").strip().lower(), []).append(pid)
    return by_id, by_name


def _unique_profile(by_name: dict, name: str) -> str:
    ids = by_name.get((name or "").strip().lower(), [])
    return ids[0] if len(ids) == 1 else ""


async def _response_scope(member: dict) -> dict:
    q = {**org_scope(member), "deleted": {"$ne": True}}
    if member["role"] == LEARNER:
        q["userId"] = member["id"]
    elif member["role"] == TRAINER:
        # Course feedback for assigned courses; trainer feedback only about this trainer — matched by profile id, or
        # (older responses without trainerId) by name only when that name belongs to exactly this one profile.
        cids = await db.courses.distinct("id", {**org_scope(member), "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})
        own = await db.trainer_profiles.find_one({**org_scope(member), "userId": member["id"], "deleted": {"$ne": True}}, {"_id": 0, "id": 1})
        clauses: list[dict] = [{"category": "Course", "courseId": {"$in": cids}}]
        if own:
            clauses.append({"category": "Trainer", "trainerId": own["id"]})
            _, by_name = await _trainer_index(member)
            if _unique_profile(by_name, member["name"]) == own["id"]:
                clauses.append({"category": "Trainer", "trainerId": {"$in": [None, ""]}, "trainerName": member["name"]})
        q["$or"] = clauses
    elif institute_scope(member).get("institute_id"):
        q["userId"] = {"$in": await db.users.distinct("id", institute_scope(member))}
    return q


def _clean(answers: dict) -> dict:
    return {k: v.strip() if isinstance(v, str) else v for k, v in answers.items()}


# ---------------------------------------------------------------- forms
@router.get("/forms", response_model=list[FeedbackFormOut])
async def list_forms(member: dict = Depends(current_member)):
    return await db.feedback_forms.find({**org_scope(member), "deleted": {"$ne": True}}, PROJ).sort("updatedAt", 1).to_list(500)


@router.post("/forms", response_model=FeedbackFormOut, status_code=201)
async def create_form(body: FeedbackFormIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    org = org_scope(member)
    fid = body.id if body.id and not await db.feedback_forms.find_one({**org, "id": body.id}, {"_id": 1}) else new_id("fbf")
    doc = {**body.model_dump(), "id": fid, "updatedAt": now_iso(), **org, "updated_by": member["id"]}
    await db.feedback_forms.insert_one(doc)
    await audit(member, "Feedback form created", "feedback_form", fid, body.title, body.category, request)
    return {k: v for k, v in doc.items() if k not in PROJ}


@router.put("/forms/{form_id}", response_model=FeedbackFormOut)
async def update_form(form_id: str, body: FeedbackFormIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    q = {**org_scope(member), "id": form_id, "deleted": {"$ne": True}}
    if not await db.feedback_forms.find_one(q, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Feedback form not found")
    await db.feedback_forms.update_one(q, {"$set": {**body.model_dump(exclude={"id"}), "updatedAt": now_iso(), "updated_by": member["id"]}})
    await audit(member, "Feedback form updated", "feedback_form", form_id, body.title, "", request)
    return await db.feedback_forms.find_one(q, PROJ)


@router.delete("/forms/{form_id}", status_code=204)
async def delete_form(form_id: str, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    q = {**org_scope(member), "id": form_id, "deleted": {"$ne": True}}
    form = await db.feedback_forms.find_one(q, {"_id": 0, "title": 1})
    if not form:
        raise HTTPException(status_code=404, detail="Feedback form not found")
    if await db.feedback_responses.find_one({**org_scope(member), "formId": form_id, "deleted": {"$ne": True}}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="This form has responses — deactivate it instead.")
    await db.feedback_forms.update_one(q, {"$set": {"deleted": True, "updatedAt": now_iso(), "updated_by": member["id"]}})  # soft delete
    await audit(member, "Feedback form deleted", "feedback_form", form_id, form["title"], "", request)
    return Response(status_code=204)


# ---------------------------------------------------------------- responses
@router.get("/responses", response_model=list[FeedbackResponseOut])
async def list_responses(member: dict = Depends(current_member)):
    return await db.feedback_responses.find(await _response_scope(member), PROJ).sort("submittedAt", -1).to_list(20000)


@router.post("/responses", response_model=FeedbackResponseOut, status_code=201)
async def submit_response(body: FeedbackResponseIn, request: Request, member: dict = Depends(current_member)):
    org = org_scope(member)
    form = await db.feedback_forms.find_one({**org, "id": body.formId, "deleted": {"$ne": True}, "active": True}, {"_id": 0})
    if not form:
        raise HTTPException(status_code=404, detail="Feedback form not found or inactive")
    if not await is_enrolled(body.courseId, member):
        raise HTTPException(status_code=403, detail="You can only give feedback on courses you are enrolled in.")
    key = {**org, "formId": body.formId, "userId": member["id"], "courseId": body.courseId, "trainerName": body.trainerName, "deleted": {"$ne": True}}
    if await db.feedback_responses.find_one(key, {"_id": 1}):
        raise HTTPException(status_code=409, detail="You've already submitted this feedback.")
    rid = body.id if body.id and not await db.feedback_responses.find_one({**org, "id": body.id}, {"_id": 1}) else new_id("fbr")
    trainer_id = ""
    if form["category"] == "Trainer" and body.trainerName:  # stable link, server-derived only when the name is unambiguous
        trainer_id = _unique_profile((await _trainer_index(member))[1], body.trainerName)
    doc = {"id": rid, "formId": body.formId, "formTitle": form["title"], "category": form["category"], "userId": member["id"], "courseId": body.courseId,
           "trainerName": body.trainerName if form["category"] == "Trainer" else "", "trainerId": trainer_id, "answers": _clean(body.answers), "submittedAt": now_iso(), "hidden": False, **org}
    await db.feedback_responses.insert_one(doc)
    await audit(member, "Feedback submitted", "feedback_response", rid, form["title"], body.courseId, request)
    return {k: v for k, v in doc.items() if k not in PROJ}


@router.put("/responses/{response_id}", response_model=FeedbackResponseOut)
async def edit_response(response_id: str, body: AnswersIn, member: dict = Depends(current_member)):
    q = {**org_scope(member), "id": response_id, "userId": member["id"], "deleted": {"$ne": True}}
    if not await db.feedback_responses.find_one(q, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Feedback response not found")
    await db.feedback_responses.update_one(q, {"$set": {"answers": _clean(body.answers), "updatedAt": now_iso()}})
    return await db.feedback_responses.find_one(q, PROJ)


@router.patch("/responses/{response_id}/hidden", response_model=FeedbackResponseOut)
async def set_hidden(response_id: str, body: HiddenIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    q = {**await _response_scope(member), "id": response_id}
    if not await db.feedback_responses.find_one(q, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Feedback response not found")
    await db.feedback_responses.update_one(q, {"$set": {"hidden": body.hidden}})
    await audit(member, "Review hidden" if body.hidden else "Review shown", "feedback_response", response_id, "", "", request)
    return await db.feedback_responses.find_one(q, PROJ)


@router.get("/trainer-scores", response_model=dict[str, TrainerScore])
async def trainer_scores(member: dict = Depends(current_member)):
    """Average 'overall' rating per trainer profile id, from submitted Trainer-category responses. Responses carry a
    `trainerId`; older ones without it fall back to their trainer name only when exactly one profile has that name
    (ambiguous or unknown names are left out rather than guessed)."""
    if member["role"] == LEARNER:
        raise HTTPException(status_code=403, detail="Not available for learners.")
    overall = {f["id"]: next((x["id"] for x in f["questions"] if x.get("metric") == "overall"), None)
               async for f in db.feedback_forms.find(org_scope(member), {"_id": 0, "id": 1, "questions": 1})}
    by_id, by_name = await _trainer_index(member)
    sums: dict[str, list] = {}
    async for r in db.feedback_responses.find({**await _response_scope(member), "category": "Trainer"}, {"_id": 0, "formId": 1, "trainerId": 1, "trainerName": 1, "answers": 1}):
        pid = r.get("trainerId") if r.get("trainerId") in by_id else _unique_profile(by_name, r.get("trainerName", ""))
        if not pid:
            continue
        s = sums.setdefault(pid, [0.0, 0, 0])  # rating sum, rated count, responses
        s[2] += 1
        v = r["answers"].get(overall.get(r["formId"]) or "")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            s[0] += v
            s[1] += 1
    return {pid: {"avg": round(s[0] / s[1], 1) if s[1] else None, "count": s[2]} for pid, s in sums.items()}


@router.post("/import", response_model=list[FeedbackFormOut])
async def import_feedback(body: FeedbackImportIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    """One-time move of this browser's forms and responses (once per org; ids kept; never overwrites)."""
    org = org_scope(member)
    if (await db.organizations.update_one({"id": member["org_id"], "feedback_imported": {"$ne": True}}, {"$set": {"feedback_imported": True}})).matched_count:
        users = set(await db.users.distinct("id", org))
        for f in body.forms:
            await db.feedback_forms.update_one({**org, "id": f.id}, {"$setOnInsert": {**f.model_dump(), "updatedAt": f.updatedAt or now_iso()}}, upsert=True)
        for r in body.responses:
            if r.userId in users:
                await db.feedback_responses.update_one({**org, "id": r.id}, {"$setOnInsert": r.model_dump()}, upsert=True)
        await audit(member, "Feedback imported", "organization", member["org_id"], "", f"{len(body.forms)} forms, {len(body.responses)} responses", request)
    return await list_forms(member)
