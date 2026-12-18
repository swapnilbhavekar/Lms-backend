"""Shared course-level access rules for content, files and videos (always org-scoped from the session)."""
from fastapi import HTTPException

from lib.auth import LEARNER, TRAINER, org_scope
from lib.db import db

ACCESS_STATES = ["Approved", "Completed"]


async def institute_course_ids(member: dict) -> set[str] | None:
    """Coaching-institute rule for learners: the course ids an ACTIVE institute marks visible — the only courses its
    learners may discover / self-enroll in. None = no institute restriction (not a learner, no institute, or the
    institute is Inactive → normal org catalog). Membership comes from server records only (users.institute_id,
    cross-checked against the institute's learnerIds), never from the request."""
    if member["role"] != LEARNER:
        return None
    user = await db.users.find_one({**org_scope(member), "id": member["id"]}, {"_id": 0, "institute_id": 1})
    iid = (user or {}).get("institute_id")
    if not iid:
        return None
    inst = await db.institutes.find_one({**org_scope(member), "id": iid, "status": "Active", "learnerIds": member["id"], "deleted": {"$ne": True}},
                                        {"_id": 0, "courses": 1})
    if not inst:
        return None
    return {c["courseId"] for c in inst.get("courses") or [] if c.get("courseId") and c.get("visible", True)}


async def load_course(course_id: str, member: dict) -> dict:
    course = await db.courses.find_one({**org_scope(member), "id": course_id}, {"_id": 0, "id": 1, "name": 1, "status": 1, "trainerIds": 1, "instructor": 1})
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    return course


def can_manage(course: dict, member: dict) -> bool:
    """Admins/content managers (courses.manage) or a trainer assigned to this course."""
    if "courses.manage" in member["permissions"]:
        return True
    return member["role"] == TRAINER and (member["id"] in (course.get("trainerIds") or []) or course.get("instructor") == member["name"])


async def is_enrolled(course_id: str, member: dict) -> bool:
    return bool(await db.enrollments.find_one({**org_scope(member), "userId": member["id"], "targetType": "course", "targetId": course_id,
                                               "state": {"$in": ACCESS_STATES}}, {"_id": 1}))


async def require_view(course_id: str, member: dict) -> tuple[dict, bool]:
    """Returns (course, manage). Learners must hold an approved/completed enrollment; other staff roles may view."""
    course = await load_course(course_id, member)
    manage = can_manage(course, member)
    if manage:
        return course, True
    if member["role"] == LEARNER:
        if not await is_enrolled(course_id, member):
            raise HTTPException(status_code=403, detail="Enroll in this course to access its content.")
    elif member["role"] == TRAINER and course.get("status") != "Published":
        raise HTTPException(status_code=403, detail="You aren't assigned to this course.")
    return course, False


async def require_manage(course_id: str, member: dict) -> dict:
    course = await load_course(course_id, member)
    if not can_manage(course, member):
        raise HTTPException(status_code=403, detail="Only administrators or the course's assigned trainers can manage its content.")
    return course
