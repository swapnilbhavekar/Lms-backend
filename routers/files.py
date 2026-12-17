"""Course files (videos, PDFs, attachments) in Emergent managed object storage. MongoDB keeps metadata only.
Downloads are proxied through here (no public URLs) and checked against org + course access on every request."""
import os
import tempfile
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from lib.auth import LEARNER, TRAINER, audit, current_member, now_iso, org_scope
from lib.course_access import require_manage, require_view
from lib.db import db
from lib.storage import APP_PREFIX, MAX_UPLOAD_BYTES, StorageError, cached_copy, put_file
from models.content import StoredFile

router = APIRouter(prefix="/files", tags=["files"])
HIDE = {"_id": 0}


def _out(doc: dict) -> dict:
    return {"id": doc["id"], "name": doc["original_filename"], "size": doc["size"], "contentType": doc["content_type"], "courseId": doc["courseId"], "url": f"/api/files/{doc['id']}"}


@router.post("", response_model=StoredFile, status_code=201)
async def upload_file(request: Request, file: UploadFile = File(...), courseId: str = Form(...), purpose: str = Form("resource"),
                      member: dict = Depends(current_member)):
    if purpose == "submission":  # learner assignment attachment: enrolled learners of the course
        course, manage = await require_view(courseId, member)
        if member["role"] != LEARNER:
            raise HTTPException(status_code=403, detail="Only learners upload assignment submissions.")
    else:
        course = await require_manage(courseId, member)
    ctype = file.content_type or "application/octet-stream"
    if purpose == "video" and not ctype.startswith("video/"):
        raise HTTPException(status_code=422, detail="Choose a video file (MP4, WebM or MOV).")
    fd, tmp = tempfile.mkstemp(prefix="lms-up-")
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:  # streamed to disk; stored byte-for-byte (no compression or transcoding)
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail=f"“{file.filename}” is larger than the 200 MB per-file limit.")
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=422, detail="The file is empty.")
        ext = (file.filename or "").rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else "bin"
        fid = f"file-{uuid.uuid4().hex}"
        try:
            result = await put_file(f"{APP_PREFIX}/{member['org_id']}/{courseId}/{fid}.{ext}", tmp, ctype)
        except StorageError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc))
        doc = {"id": fid, **org_scope(member), "courseId": courseId, "purpose": purpose, "storage_path": result["path"], "original_filename": file.filename or fid,
               "content_type": ctype, "size": size, "is_deleted": False, "created_at": now_iso(), "created_by": member["id"]}
        await db.files.insert_one(dict(doc))
        await audit(member, "File uploaded", "course", courseId, course["name"], f"{doc['original_filename']} ({size // 1024} KB)", request)
        return _out(doc)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


@router.get("/{file_id}")
async def download_file(file_id: str, member: dict = Depends(current_member)):
    doc = await db.files.find_one({**org_scope(member), "id": file_id, "is_deleted": False}, HIDE)
    if not doc:
        raise HTTPException(status_code=404, detail="File not found")
    _, manage = await require_view(doc["courseId"], member)
    if member["role"] == TRAINER and not manage:
        # Course files are for the course's own trainers (plus admins and enrolled learners), not every trainer.
        raise HTTPException(status_code=403, detail="Only this course's trainers can open its files.")
    if doc.get("purpose") == "submission" and doc.get("created_by") != member["id"] and not manage:
        raise HTTPException(status_code=403, detail="Only the learner and the course's staff can open this submission.")
    if member["role"] == LEARNER and doc.get("purpose") == "video":
        await _check_video_access(file_id, member)
    try:
        path = await cached_copy(file_id, doc["storage_path"])
    except StorageError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    # FileResponse answers HTTP Range requests, so the player can seek/resume without re-downloading.
    return FileResponse(path, media_type=doc["content_type"], filename=doc["original_filename"], content_disposition_type="inline",
                        headers={"Cache-Control": "private, max-age=3600"})


async def _check_video_access(file_id: str, member: dict):
    from routers.videos import learner_can_watch  # local import: videos imports nothing from here
    video = await db.videos.find_one({**org_scope(member), "fileId": file_id, "deleted": {"$ne": True}}, HIDE)
    if not video or not await learner_can_watch(video, member, check_window=True):
        raise HTTPException(status_code=403, detail="This video isn't available to you.")


@router.delete("/{file_id}", status_code=204)
async def delete_file(file_id: str, request: Request, member: dict = Depends(current_member)):
    doc = await db.files.find_one({**org_scope(member), "id": file_id, "is_deleted": False}, HIDE)
    if not doc:
        raise HTTPException(status_code=404, detail="File not found")
    course = await require_manage(doc["courseId"], member)
    if await db.videos.count_documents({**org_scope(member), "fileId": file_id, "deleted": {"$ne": True}}):
        raise HTTPException(status_code=409, detail="A video still uses this file — delete or re-upload the video first.")
    await db.files.update_one({"id": file_id}, {"$set": {"is_deleted": True, "deleted_at": now_iso(), "deleted_by": member["id"]}})  # storage has no delete API
    await audit(member, "File deleted", "course", doc["courseId"], course["name"], doc["original_filename"], request)
