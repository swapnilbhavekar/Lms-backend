"""Learning content per course: modules → chapters → lessons (+ resources, versions), stored as one ordered
document per course in `course_content`. Every write is atomic (revision-guarded) and returns the full tree."""
import uuid
from datetime import datetime, timezone
from typing import Callable, List

from fastapi import APIRouter, Depends, HTTPException, Request
from pymongo.errors import DuplicateKeyError

from lib.auth import audit, current_member, now_iso, org_scope
from lib.course_access import require_manage, require_view
from lib.db import db
from models.content import CLesson, CModule, ContentTree, LessonPublishIn, LessonSave, ModulePatch, MoveIn, RestoreIn, TitleIn

router = APIRouter(prefix="/courses/{course_id}/content", tags=["content"])


def _uid() -> str:
    return uuid.uuid4().hex[:10]


def _live(item: dict) -> bool:
    if item.get("visibility") == "Hidden":
        return False
    if item.get("publish") == "Published":
        return True
    return item.get("publish") == "Scheduled" and bool(item.get("publishAt")) and item["publishAt"] <= datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")


def _learner_view(modules: list) -> list:
    out = []
    for m in modules:
        if not _live(m):
            continue
        chapters = [{**c, "lessons": [{**l, "versions": []} for l in c["lessons"] if _live(l)]} for c in m["chapters"]]
        out.append({**m, "chapters": chapters})
    return out


def _all_lessons(modules: list) -> list:
    return [l for m in modules for c in m["chapters"] for l in c["lessons"]]


def _validate(modules: list):
    ids = [m["id"] for m in modules] + [c["id"] for m in modules for c in m["chapters"]] + [l["id"] for l in _all_lessons(modules)]
    if len(ids) != len(set(ids)):
        raise HTTPException(status_code=422, detail="Module, chapter and lesson ids must be unique within a course.")
    lesson_ids = {l["id"] for l in _all_lessons(modules)}
    for l in _all_lessons(modules):
        l["prerequisiteIds"] = [p for p in l.get("prerequisiteIds", []) if p in lesson_ids and p != l["id"]]


async def _doc(course_id: str, member: dict) -> dict | None:
    return await db.course_content.find_one({**org_scope(member), "courseId": course_id}, {"_id": 0})


def _tree(course_id: str, doc: dict | None, manage: bool) -> dict:
    modules = (doc or {}).get("modules", [])
    return {"courseId": course_id, "initialized": doc is not None, "revision": (doc or {}).get("revision", 0), "canManage": manage,
            "modules": modules if manage else _learner_view(modules)}


async def _mutate(course_id: str, member: dict, fn: Callable[[list], str], request: Request) -> dict:
    """Load → apply fn(modules) → save if the revision is unchanged. fn returns an audit description."""
    course = await require_manage(course_id, member)
    doc = await _doc(course_id, member)
    if doc is None:
        raise HTTPException(status_code=409, detail="This course's content hasn't been set up yet — reload the page.")
    modules = doc["modules"]
    detail = fn(modules)
    _validate(modules)
    res = await db.course_content.update_one({**org_scope(member), "courseId": course_id, "revision": doc["revision"]},
                                             {"$set": {"modules": modules, "updated_at": now_iso(), "updated_by": member["id"]}, "$inc": {"revision": 1}})
    if res.matched_count == 0:
        raise HTTPException(status_code=409, detail="Someone else just changed this course's content — reload and try again.")
    await audit(member, "Course content updated", "course", course_id, course["name"], detail, request)
    return _tree(course_id, {**doc, "modules": modules, "revision": doc["revision"] + 1}, True)


def _find_module(modules: list, mid: str) -> dict:
    m = next((m for m in modules if m["id"] == mid), None)
    if not m:
        raise HTTPException(status_code=404, detail="Module not found")
    return m


def _find_chapter(modules: list, cid: str) -> tuple[dict, dict]:
    for m in modules:
        for c in m["chapters"]:
            if c["id"] == cid:
                return m, c
    raise HTTPException(status_code=404, detail="Chapter not found")


def _find_lesson(modules: list, lid: str) -> tuple[dict, dict]:
    for m in modules:
        for c in m["chapters"]:
            for l in c["lessons"]:
                if l["id"] == lid:
                    return c, l
    raise HTTPException(status_code=404, detail="Lesson not found")


async def _guard_delete(course_id: str, member: dict, lesson_ids: List[str]):
    """Videos mapped to a lesson must be remapped or deleted first (prerequisite links are cleaned automatically)."""
    n = await db.videos.count_documents({**org_scope(member), "courseId": course_id, "lessonId": {"$in": lesson_ids}, "deleted": {"$ne": True}})
    if n:
        raise HTTPException(status_code=409, detail=f"{n} video{'s are' if n > 1 else ' is'} mapped to this content — remap or delete {'them' if n > 1 else 'it'} in Video Learning first.")


# ---------------------------------------------------------------- read / one-time import

@router.get("", response_model=ContentTree)
async def get_content(course_id: str, member: dict = Depends(current_member)):
    _, manage = await require_view(course_id, member)
    return _tree(course_id, await _doc(course_id, member), manage)


@router.post("/import", response_model=ContentTree, status_code=201)
async def import_content(course_id: str, modules: List[CModule], request: Request, member: dict = Depends(current_member)):
    """First-time setup: the structure previously kept in the browser (or seeded from the course curriculum),
    ids preserved. Only runs once per course — later calls return 409 and change nothing."""
    course = await require_manage(course_id, member)
    data = [m.model_dump() for m in modules]
    _validate(data)
    try:
        await db.course_content.insert_one({**org_scope(member), "courseId": course_id, "modules": data, "revision": 1,
                                            "created_at": now_iso(), "created_by": member["id"], "updated_at": now_iso()})
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Content for this course already exists.")
    await audit(member, "Course content imported", "course", course_id, course["name"], f"{len(data)} modules", request)
    return _tree(course_id, {"modules": data, "revision": 1}, True)


# ---------------------------------------------------------------- modules

@router.post("/modules", response_model=ContentTree)
async def add_module(course_id: str, body: TitleIn, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        mods.append({"id": _uid(), "title": body.title.strip(), "visibility": "Visible", "publish": "Draft", "chapters": []})
        return f"module “{body.title.strip()}” added"
    return await _mutate(course_id, member, fn, request)


@router.patch("/modules/{module_id}", response_model=ContentTree)
async def update_module(course_id: str, module_id: str, body: ModulePatch, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        m = _find_module(mods, module_id)
        m.update({k: (v.strip() if k == "title" else v) for k, v in body.model_dump(exclude_none=True).items()})
        return f"module “{m['title']}” updated"
    return await _mutate(course_id, member, fn, request)


@router.delete("/modules/{module_id}", response_model=ContentTree)
async def delete_module(course_id: str, module_id: str, request: Request, member: dict = Depends(current_member)):
    doc = await _doc(course_id, member)
    m = _find_module((doc or {}).get("modules", []), module_id)
    await _guard_delete(course_id, member, [l["id"] for c in m["chapters"] for l in c["lessons"]])

    def fn(mods):
        mods[:] = [x for x in mods if x["id"] != module_id]
        return f"module “{m['title']}” deleted"
    return await _mutate(course_id, member, fn, request)


# ---------------------------------------------------------------- chapters

@router.post("/modules/{module_id}/chapters", response_model=ContentTree)
async def add_chapter(course_id: str, module_id: str, body: TitleIn, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        _find_module(mods, module_id)["chapters"].append({"id": _uid(), "title": body.title.strip(), "lessons": []})
        return f"chapter “{body.title.strip()}” added"
    return await _mutate(course_id, member, fn, request)


@router.patch("/chapters/{chapter_id}", response_model=ContentTree)
async def rename_chapter(course_id: str, chapter_id: str, body: TitleIn, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        _find_chapter(mods, chapter_id)[1]["title"] = body.title.strip()
        return f"chapter renamed “{body.title.strip()}”"
    return await _mutate(course_id, member, fn, request)


@router.delete("/chapters/{chapter_id}", response_model=ContentTree)
async def delete_chapter(course_id: str, chapter_id: str, request: Request, member: dict = Depends(current_member)):
    doc = await _doc(course_id, member)
    _, ch = _find_chapter((doc or {}).get("modules", []), chapter_id)
    await _guard_delete(course_id, member, [l["id"] for l in ch["lessons"]])

    def fn(mods):
        m, _ = _find_chapter(mods, chapter_id)
        m["chapters"] = [c for c in m["chapters"] if c["id"] != chapter_id]
        return f"chapter “{ch['title']}” deleted"
    return await _mutate(course_id, member, fn, request)


# ---------------------------------------------------------------- lessons

@router.post("/chapters/{chapter_id}/lessons", response_model=ContentTree)
async def add_lesson(course_id: str, chapter_id: str, body: TitleIn, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        _find_chapter(mods, chapter_id)[1]["lessons"].append(CLesson(id=_uid(), title=body.title.strip()).model_dump())
        return f"lesson “{body.title.strip()}” added"
    return await _mutate(course_id, member, fn, request)


@router.put("/lessons/{lesson_id}", response_model=ContentTree)
async def save_lesson(course_id: str, lesson_id: str, body: LessonSave, request: Request, member: dict = Depends(current_member)):
    """Saves the lesson as a new version; the previous title/topics/resources are kept in its version history."""
    if body.publish == "Scheduled" and not body.publishAt:
        raise HTTPException(status_code=422, detail="Pick a publish date for scheduled content.")

    def fn(mods):
        _, l = _find_lesson(mods, lesson_id)
        prev = {"version": l["version"], "note": body.note.strip() or "Previous version", "savedAt": now_iso(),
                "snapshot": {"title": l["title"], "topics": l["topics"], "resources": l["resources"]}}
        l.update({"title": body.title.strip(), "topics": body.topics, "resources": [r.model_dump() for r in body.resources], "visibility": body.visibility,
                  "publish": body.publish, "publishAt": body.publishAt if body.publish == "Scheduled" else None, "prerequisiteIds": body.prerequisiteIds,
                  "version": l["version"] + 1, "versions": [prev, *l["versions"]][:50]})
        return f"lesson “{l['title']}” saved as v{l['version']}"
    return await _mutate(course_id, member, fn, request)


@router.patch("/lessons/{lesson_id}", response_model=ContentTree)
async def rename_lesson(course_id: str, lesson_id: str, body: TitleIn, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        _find_lesson(mods, lesson_id)[1]["title"] = body.title.strip()
        return f"lesson renamed “{body.title.strip()}”"
    return await _mutate(course_id, member, fn, request)


@router.post("/lessons/{lesson_id}/publish", response_model=ContentTree)
async def publish_lesson(course_id: str, lesson_id: str, body: LessonPublishIn, request: Request, member: dict = Depends(current_member)):
    """Publish / unpublish a single lesson without creating a content version (same permission as other edits)."""
    def fn(mods):
        _, l = _find_lesson(mods, lesson_id)
        l["publish"], l["publishAt"] = body.publish, None
        return f"lesson “{l['title']}” {'published' if body.publish == 'Published' else 'moved to draft'}"
    return await _mutate(course_id, member, fn, request)


@router.post("/lessons/{lesson_id}/restore", response_model=ContentTree)
async def restore_lesson(course_id: str, lesson_id: str, body: RestoreIn, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        _, l = _find_lesson(mods, lesson_id)
        v = next((v for v in l["versions"] if v["version"] == body.version), None)
        if not v:
            raise HTTPException(status_code=404, detail="Version not found")
        prev = {"version": l["version"], "note": f"Before restoring v{body.version}", "savedAt": now_iso(),
                "snapshot": {"title": l["title"], "topics": l["topics"], "resources": l["resources"]}}
        l.update({**v["snapshot"], "version": l["version"] + 1, "versions": [prev, *l["versions"]][:50]})
        return f"lesson “{l['title']}” restored from v{body.version}"
    return await _mutate(course_id, member, fn, request)


@router.delete("/lessons/{lesson_id}", response_model=ContentTree)
async def delete_lesson(course_id: str, lesson_id: str, request: Request, member: dict = Depends(current_member)):
    await _guard_delete(course_id, member, [lesson_id])

    def fn(mods):
        c, l = _find_lesson(mods, lesson_id)
        c["lessons"] = [x for x in c["lessons"] if x["id"] != lesson_id]
        return f"lesson “{l['title']}” deleted"
    return await _mutate(course_id, member, fn, request)


# ---------------------------------------------------------------- ordering / publishing

@router.post("/move", response_model=ContentTree)
async def move(course_id: str, body: MoveIn, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        if body.kind == "module":
            arr = mods
        elif body.kind == "chapter":
            arr = _find_chapter(mods, body.id)[0]["chapters"]
        else:
            arr = _find_lesson(mods, body.id)[0]["lessons"]
        i = next(i for i, x in enumerate(arr) if x["id"] == body.id)
        j = i + body.delta
        if 0 <= j < len(arr):
            arr[i], arr[j] = arr[j], arr[i]
        return f"{body.kind} reordered"
    return await _mutate(course_id, member, fn, request)


@router.post("/publish-all", response_model=ContentTree)
async def publish_all(course_id: str, request: Request, member: dict = Depends(current_member)):
    def fn(mods):
        for m in mods:
            m["publish"] = "Published"
            for l in (l for c in m["chapters"] for l in c["lessons"]):
                l.update({"publish": "Published", "publishAt": None})
        return "all content published"
    return await _mutate(course_id, member, fn, request)
