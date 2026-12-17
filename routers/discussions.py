"""Course discussions & replies (collections `discussions`, `discussion_replies`; org-scoped, soft-deleted).

Visibility: learners — courses they're enrolled in (approved/completed); trainers — courses assigned to them; other staff —
the organization's courses (institute-bound Training Managers: threads by their institute's users). Moderated (hidden)
content is only returned to moderators and its author.
Actions: post — anyone who can see the course (replies not on Closed threads, except staff); edit — author; status —
staff or the thread's author; pin — staff; hide/restore — `courses.manage`; delete — author or `courses.manage`.
Author id/name/role always come from the signed-in member, never from the request.
"""
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from lib.auth import LEARNER, TRAINER, audit, current_member, institute_scope, now_iso, org_scope
from lib.course_access import ACCESS_STATES
from lib.db import db
from models.discussions import Discussion, DiscussionReply, ForumOut

router = APIRouter(tags=["discussions"])
PROJ = {"_id": 0, "org_id": 0, "deleted": 0}
LOCKED = {"authorId", "authorName", "authorRole", "createdAt"}


def _role(member: dict) -> str:
    return "Learner" if member["role"] == LEARNER else "Trainer" if member["role"] == TRAINER else "Admin"


def _moderator(member: dict) -> bool:
    return "courses.manage" in member["permissions"]


async def _course_ids(member: dict) -> list[str] | None:
    """Courses whose discussions the member may see (None = every course in the organization)."""
    org = org_scope(member)
    if member["role"] == LEARNER:
        return await db.enrollments.distinct("targetId", {**org, "userId": member["id"], "targetType": "course", "state": {"$in": ACCESS_STATES}})
    if member["role"] == TRAINER:
        return await db.courses.distinct("id", {**org, "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})
    return None


async def _thread_scope(member: dict) -> dict:
    q = {**org_scope(member), "deleted": {"$ne": True}}
    cids = await _course_ids(member)
    if cids is not None:
        q["courseId"] = {"$in": cids}
    if institute_scope(member).get("institute_id"):
        q["authorId"] = {"$in": await db.users.distinct("id", institute_scope(member))}
    if not _moderator(member):
        q["$or"] = [{"moderated": None}, {"authorId": member["id"]}]
    return q


async def _visible_thread(member: dict, discussion_id: str) -> dict:
    d = await db.discussions.find_one({**await _thread_scope(member), "id": discussion_id}, {"_id": 0})
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")
    return d


def _forbid(cond: bool, msg: str):
    if cond:
        raise HTTPException(status_code=403, detail=msg)


@router.get("/discussions", response_model=ForumOut)
async def list_forum(member: dict = Depends(current_member)):
    threads = await db.discussions.find(await _thread_scope(member), PROJ).sort("createdAt", -1).to_list(5000)
    rq = {**org_scope(member), "deleted": {"$ne": True}, "discussionId": {"$in": [t["id"] for t in threads]}}
    if not _moderator(member):
        rq["$or"] = [{"moderated": None}, {"authorId": member["id"]}]
    return {"discussions": threads, "replies": await db.discussion_replies.find(rq, PROJ).sort("createdAt", 1).to_list(50000)}


@router.put("/discussions/{discussion_id}", response_model=Discussion)
async def save_discussion(discussion_id: str, body: Discussion, request: Request, member: dict = Depends(current_member)):
    """Create (new id) or update a thread; each changed field is checked against the member's rights."""
    org = org_scope(member)
    data = body.model_dump(exclude={"id"})
    old = await db.discussions.find_one({**org, "id": discussion_id, "deleted": {"$ne": True}}, {"_id": 0})
    cids = await _course_ids(member)
    _forbid(cids is not None and body.courseId not in cids, "You can only post in your own courses.")
    if not await db.courses.find_one({**org, "id": body.courseId}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Course not found")
    if old is None:
        if await db.discussions.find_one({**org, "id": discussion_id}, {"_id": 1}):
            raise HTTPException(status_code=409, detail="Discussion id already used")
        _forbid(body.pinned and member["role"] == LEARNER, "Only staff can pin discussions.")
        doc = {**data, "status": "Open", "moderated": None, "authorId": member["id"], "authorName": member["name"], "authorRole": _role(member),
               "createdAt": now_iso(), "id": discussion_id, **org}
        await db.discussions.insert_one(doc)
        await audit(member, "Discussion posted", "discussion", discussion_id, body.title, body.courseId, request)
        return {k: v for k, v in doc.items() if k not in PROJ}
    await _visible_thread(member, discussion_id)
    own, staff = old["authorId"] == member["id"], member["role"] != LEARNER
    changed = {k for k, v in data.items() if k not in LOCKED and v != old.get(k)} - {"history"}
    _forbid(bool(changed & {"title", "body", "courseId", "editedAt"}) and not own, "Only the author can edit this discussion.")
    _forbid("status" in changed and not (staff or own), "You can't change this discussion's status.")
    _forbid("pinned" in changed and not staff, "Only staff can pin discussions.")
    _forbid("moderated" in changed and not _moderator(member), "Only moderators can hide or restore content.")
    hist = data["history"]
    _forbid(len(hist) < len(old.get("history", [])) or hist[: len(old.get("history", []))] != old.get("history", []), "History is append-only.")
    await db.discussions.update_one({**org, "id": discussion_id}, {"$set": {k: v for k, v in data.items() if k not in LOCKED}})
    if changed & {"status", "pinned", "moderated"}:
        await audit(member, "Discussion moderated", "discussion", discussion_id, body.title, ", ".join(sorted(changed & {"status", "pinned", "moderated"})), request)
    return await db.discussions.find_one({**org, "id": discussion_id}, PROJ)


@router.delete("/discussions/{discussion_id}", status_code=204)
async def delete_discussion(discussion_id: str, request: Request, member: dict = Depends(current_member)):
    d = await _visible_thread(member, discussion_id)
    _forbid(d["authorId"] != member["id"] and not _moderator(member), "Only the author or a moderator can delete this discussion.")
    org, at = org_scope(member), now_iso()
    await db.discussions.update_one({**org, "id": discussion_id}, {"$set": {"deleted": True, "deleted_at": at}})  # soft delete
    await db.discussion_replies.update_many({**org, "discussionId": discussion_id}, {"$set": {"deleted": True, "deleted_at": at}})
    await audit(member, "Discussion deleted", "discussion", discussion_id, d["title"], "", request)
    return Response(status_code=204)


@router.put("/discussion-replies/{reply_id}", response_model=DiscussionReply)
async def save_reply(reply_id: str, body: DiscussionReply, request: Request, member: dict = Depends(current_member)):
    org = org_scope(member)
    thread = await _visible_thread(member, body.discussionId)
    data = body.model_dump(exclude={"id"})
    old = await db.discussion_replies.find_one({**org, "id": reply_id, "deleted": {"$ne": True}}, {"_id": 0})
    if old is None:
        if await db.discussion_replies.find_one({**org, "id": reply_id}, {"_id": 1}):
            raise HTTPException(status_code=409, detail="Reply id already used")
        _forbid(thread["status"] == "Closed" and member["role"] == LEARNER, "This discussion is closed.")
        doc = {**data, "moderated": None, "editedAt": None, "authorId": member["id"], "authorName": member["name"], "authorRole": _role(member),
               "createdAt": now_iso(), "id": reply_id, **org}
        await db.discussion_replies.insert_one(doc)
        return {k: v for k, v in doc.items() if k not in PROJ}
    _forbid(old["discussionId"] != body.discussionId, "A reply can't move to another discussion.")
    changed = {k for k, v in data.items() if k not in LOCKED and v != old.get(k)}
    _forbid(bool(changed & {"body", "editedAt"}) and old["authorId"] != member["id"], "Only the author can edit this reply.")
    _forbid("moderated" in changed and not _moderator(member), "Only moderators can hide or restore content.")
    await db.discussion_replies.update_one({**org, "id": reply_id}, {"$set": {k: v for k, v in data.items() if k not in LOCKED}})
    if "moderated" in changed:
        await audit(member, "Reply hidden" if body.moderated else "Reply restored", "discussion_reply", reply_id, thread["title"], body.moderated or "", request)
    return await db.discussion_replies.find_one({**org, "id": reply_id}, PROJ)


@router.delete("/discussion-replies/{reply_id}", status_code=204)
async def delete_reply(reply_id: str, request: Request, member: dict = Depends(current_member)):
    org = org_scope(member)
    r = await db.discussion_replies.find_one({**org, "id": reply_id}, {"_id": 0})
    if not r:
        raise HTTPException(status_code=404, detail="Reply not found")
    if r.get("deleted"):  # already removed (e.g. together with its discussion)
        return Response(status_code=204)
    await _visible_thread(member, r["discussionId"])
    _forbid(r["authorId"] != member["id"] and not _moderator(member), "Only the author or a moderator can delete this reply.")
    await db.discussion_replies.update_one({**org, "id": reply_id}, {"$set": {"deleted": True, "deleted_at": now_iso()}})  # soft delete
    await audit(member, "Reply deleted", "discussion_reply", reply_id, "", "", request)
    return Response(status_code=204)
