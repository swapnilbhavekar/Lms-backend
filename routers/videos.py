"""Video Learning: video metadata (`videos`, org-scoped, mapped to course + lesson) and per-learner watch
progress (`video_progress`: position, duration, completed, last watched). Files live in object storage (routers/files.py)."""
import math
from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request

from lib.auth import LEARNER, audit, current_member, new_id, now_iso, org_scope, require_perm
from lib.course_access import ACCESS_STATES, require_manage
from lib.db import db
from models.content import VideoImportItem, VideoIn, VideoOut, VideoProgressIn

router = APIRouter(prefix="/videos", tags=["videos"])
HIDE = {"_id": 0, "org_id": 0, "created_at": 0, "created_by": 0, "updated_at": 0, "updated_by": 0, "deleted": 0}
PROGRESS_FIELDS = ("progressSec", "completed", "lastWatchedAt")
COMPLETE_RATIO = 0.9  # same rule as the existing player
CERT_VIDEO_THRESHOLD = 95  # certificate download rule (mirrors frontend lib/progress.ts CERT_VIDEO_THRESHOLD); not the completion ratio


def _now_local() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")


async def learner_can_watch(video: dict, member: dict, check_window: bool = False) -> bool:
    if not await db.enrollments.find_one({**org_scope(member), "userId": member["id"], "targetType": "course", "targetId": video["courseId"],
                                          "state": {"$in": ACCESS_STATES}}, {"_id": 1}):
        return False
    if video.get("access") == "Roles" and member["role"] not in (video.get("accessRoles") or []):
        return False
    if video.get("access") == "Groups" and not await db.groups.find_one(
            {**org_scope(member), "id": {"$in": video.get("accessGroups") or []}, "memberIds": member["id"]}, {"_id": 1}):
        return False
    if check_window:
        now = _now_local()
        if (video.get("availableFrom") and video["availableFrom"] > now) or (video.get("availableUntil") and video["availableUntil"] < now):
            return False
    return True


async def video_watch_status(org: dict, user_id: str, course_id: str) -> dict:
    """Certificate video rule from server data only — same calculation as frontend videoEligibility(): the course's Ready
    videos with a duration that this learner can watch (what GET /videos returns them), duration-weighted; a completed
    video counts in full, else min(progressSec, duration). percent/eligible are None when no measurable video exists."""
    user = await db.users.find_one({**org, "id": user_id}, {"_id": 0, "id": 1, "role": 1}) or {"id": user_id, "role": LEARNER}
    who = {**user, **org}
    docs = await db.videos.find({**org, "courseId": course_id, "deleted": {"$ne": True}}, HIDE).to_list(5000)
    vids = [v for v in docs if (v.get("status") or "Ready") == "Ready" and (v.get("durationSec") or 0) > 0
            and (user.get("role") != LEARNER or await learner_can_watch(v, who))]
    total = sum(v["durationSec"] for v in vids)
    if not total:
        return {"percent": None, "watchedSec": 0, "totalSec": 0, "videoCount": 0, "eligible": None}
    rows = await db.video_progress.find({**org, "userId": user_id, "videoId": {"$in": [v["id"] for v in vids]}},
                                        {"_id": 0, "videoId": 1, "progressSec": 1, "completed": 1}).to_list(len(vids))
    mine = {r["videoId"]: r for r in rows}
    watched = sum(v["durationSec"] if mine.get(v["id"], {}).get("completed") else min(max(mine.get(v["id"], {}).get("progressSec", 0) or 0, 0), v["durationSec"])
                  for v in vids)
    percent = math.floor(watched * 1000 / total) / 10
    return {"percent": percent, "watchedSec": watched, "totalSec": total, "videoCount": len(vids), "eligible": percent >= CERT_VIDEO_THRESHOLD}


async def _with_progress(member: dict, videos: list) -> list:
    rows = await db.video_progress.find({**org_scope(member), "userId": member["id"], "videoId": {"$in": [v["id"] for v in videos]}}, {"_id": 0}).to_list(len(videos) or 1)
    mine = {r["videoId"]: r for r in rows}
    for v in videos:
        p = mine.get(v["id"], {})
        v.update({"progressSec": p.get("progressSec", 0), "completed": p.get("completed", False), "lastWatchedAt": p.get("lastWatchedAt"),
                  "completedAt": p.get("completedAt")})
    return videos


async def _visible(member: dict) -> list:
    docs = await db.videos.find({**org_scope(member), "deleted": {"$ne": True}}, HIDE).sort("created_at_ts", -1).to_list(5000)
    if member["role"] == LEARNER:
        docs = [d for d in docs if await learner_can_watch(d, member)]
    return docs


async def _validate(body: VideoIn, member: dict) -> dict:
    data = body.model_dump()
    if body.lessonId:
        content = await db.course_content.find_one({**org_scope(member), "courseId": body.courseId}, {"_id": 0, "modules": 1})
        course = await db.courses.find_one({**org_scope(member), "id": body.courseId}, {"_id": 0, "curriculum": 1})
        ids = {l["id"] for m in (content or {}).get("modules", []) for c in m["chapters"] for l in c["lessons"]} | \
              {l["id"] for m in (course or {}).get("curriculum", []) for l in m.get("lessons", [])}
        if body.lessonId not in ids:
            raise HTTPException(status_code=422, detail="The selected lesson doesn't belong to this course.")
    if body.sourceType == "Upload":
        if not body.fileId:
            raise HTTPException(status_code=422, detail="Upload the video file first.")
        f = await db.files.find_one({**org_scope(member), "id": body.fileId, "is_deleted": False}, {"_id": 0})
        if not f or f["courseId"] != body.courseId:
            raise HTTPException(status_code=422, detail="The uploaded file doesn't belong to this course — upload it again.")
        data.update({"src": f"/api/files/{f['id']}", "fileName": f["original_filename"], "fileSize": f["size"]})
    else:
        if not body.src.startswith(("http://", "https://")):
            raise HTTPException(status_code=422, detail="Stream URL must start with http(s)://")
        data.update({"fileId": None, "fileName": None, "fileSize": None})
    return data


async def _get(video_id: str, member: dict) -> dict:
    doc = await db.videos.find_one({**org_scope(member), "id": video_id, "deleted": {"$ne": True}}, HIDE)
    if not doc:
        raise HTTPException(status_code=404, detail="Video not found")
    return doc


@router.get("", response_model=List[VideoOut])
async def list_videos(member: dict = Depends(current_member)):
    return await _with_progress(member, await _visible(member))


@router.post("", response_model=VideoOut, status_code=201)
async def create_video(body: VideoIn, request: Request, member: dict = Depends(current_member)):
    course = await require_manage(body.courseId, member)
    data = await _validate(body, member)
    doc = {**data, "id": new_id("vid"), "status": "Ready", "uploadProgress": 100, **org_scope(member), "created_at": now_iso(),
           "created_at_ts": datetime.now(timezone.utc).timestamp(), "created_by": member["id"]}
    await db.videos.insert_one(dict(doc))
    await audit(member, "Video added", "course", body.courseId, course["name"], data["title"], request)
    return (await _with_progress(member, [{k: v for k, v in doc.items() if k not in HIDE}]))[0]


@router.put("/{video_id}", response_model=VideoOut)
async def update_video(video_id: str, body: VideoIn, request: Request, member: dict = Depends(current_member)):
    old = await _get(video_id, member)
    course = await require_manage(old["courseId"], member)
    if body.courseId != old["courseId"]:
        await require_manage(body.courseId, member)
    data = await _validate(body, member)
    await db.videos.update_one({**org_scope(member), "id": video_id}, {"$set": {**data, "updated_at": now_iso(), "updated_by": member["id"]}})
    await audit(member, "Video updated", "course", body.courseId, course["name"], data["title"], request)
    return (await _with_progress(member, [{**old, **data}]))[0]


@router.delete("/{video_id}", status_code=204)
async def delete_video(video_id: str, request: Request, member: dict = Depends(current_member)):
    old = await _get(video_id, member)
    course = await require_manage(old["courseId"], member)
    # Soft delete keeps learner progress history; the stored file is soft-deleted with it.
    await db.videos.update_one({**org_scope(member), "id": video_id}, {"$set": {"deleted": True, "updated_at": now_iso(), "updated_by": member["id"]}})
    if old.get("fileId"):
        await db.files.update_one({**org_scope(member), "id": old["fileId"]}, {"$set": {"is_deleted": True, "deleted_at": now_iso()}})
    await audit(member, "Video deleted", "course", old["courseId"], course["name"], old["title"], request)


@router.put("/{video_id}/progress", response_model=VideoOut)
async def save_progress(video_id: str, body: VideoProgressIn, member: dict = Depends(current_member)):
    """The signed-in user's own position only (user id comes from the session, never the request)."""
    video = await _get(video_id, member)
    if member["role"] == LEARNER and not await learner_can_watch(video, member):
        raise HTTPException(status_code=403, detail="This video isn't available to you.")
    total = body.durationSec or video.get("durationSec") or 0
    pos = min(body.progressSec, total) if total else body.progressSec
    scope = {**org_scope(member), "userId": member["id"], "videoId": video_id}
    old = await db.video_progress.find_one(scope, {"_id": 0, "completed": 1}) or {}
    completed = bool(old.get("completed") or body.completed or (total > 0 and pos / total >= COMPLETE_RATIO))
    if body.completed and total:
        pos = total
    at = now_iso()
    await db.video_progress.update_one(scope, {"$set": {"progressSec": round(pos), "durationSec": round(total), "completed": completed, "lastWatchedAt": at,
                                                        "courseId": video["courseId"]}, "$setOnInsert": {"firstWatchedAt": at}}, upsert=True)
    if completed and not old.get("completed"):
        # Real incomplete → completed transition: stamp the completion time once. The $exists guard makes concurrent
        # completions keep the first value and never overwrites it; older completions are never backfilled.
        await db.video_progress.update_one({**scope, "completed": True, "completedAt": {"$exists": False}}, {"$set": {"completedAt": at}})
    completed_at = (await db.video_progress.find_one(scope, {"_id": 0, "completedAt": 1}) or {}).get("completedAt")
    if body.durationSec and not video.get("durationSec"):  # first real playback records the duration
        await db.videos.update_one({**org_scope(member), "id": video_id}, {"$set": {"durationSec": round(body.durationSec)}})
        video["durationSec"] = round(body.durationSec)
    return {**video, "progressSec": round(pos), "completed": completed, "lastWatchedAt": at, "completedAt": completed_at}


@router.post("/import", response_model=List[VideoOut])
async def import_videos(items: List[VideoImportItem], request: Request, member: dict = Depends(require_perm("courses.manage"))):
    """One-time move of the browser video library (ids preserved). Runs once per organization; uploads that only
    existed in the old browser session can't be recovered and are kept with an empty source (re-upload from Edit)."""
    res = await db.organizations.update_one({"id": member["org_id"], "videos_imported": {"$ne": True}}, {"$set": {"videos_imported": True}})
    if res.matched_count:
        courses = set(await db.courses.distinct("id", org_scope(member)))
        existing = set(await db.videos.distinct("id", org_scope(member)))
        ts = datetime.now(timezone.utc).timestamp()
        docs = []
        for i, v in enumerate(items):
            if v.courseId not in courses or v.id in existing:
                continue
            d = v.model_dump(exclude=set(PROGRESS_FIELDS))
            if d["sourceType"] == "Upload" and not d.get("fileId"):
                d["src"] = ""
            docs.append({**d, "status": "Ready", "uploadProgress": 100, **org_scope(member), "created_at": now_iso(), "created_at_ts": ts - i, "created_by": member["id"]})
        if docs:
            await db.videos.insert_many(docs)
        await audit(member, "Videos imported", "organization", member["org_id"], "", f"{len(docs)} videos", request)
    return await list_videos(member)
