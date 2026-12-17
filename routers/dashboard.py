"""Dashboard analytics (GET /api/dashboard) computed from existing collections: users, courses, enrollments,
course_content, videos/video_progress and audit_logs. Org-scoped from the session and narrowed by role:
admins → organization; Training Manager with an institute → that institute's learners; Trainer → assigned
courses; Learner → own records. Learner performance, certificates and learning paths come from their server
collections; `unavailable` stays in the response for any future widget without server data (never invented)."""
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from lib.auth import LEARNER, TRAINER, TRAINING_MANAGER, current_member, institute_scope, org_scope
from lib.dates import today_iso
from lib.db import db
from routers.exams import _result as exam_result

router = APIRouter(prefix="/dashboard", tags=["dashboard"])
STATES = ["Pending", "Approved", "Completed", "Cancelled", "Rejected"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class Overview(BaseModel):
    totalUsers: int
    activeUsers: int
    totalCourses: int
    publishedCourses: int
    draftCourses: int
    totalEnrollments: int
    activeEnrollments: int
    completedEnrollments: int
    pendingApprovals: int


class MonthPoint(BaseModel):
    key: str  # yyyy-mm
    month: str
    enrollments: int
    completions: int


class CourseStat(BaseModel):
    id: str
    name: str
    category: str
    status: str
    instructor: str
    gradient: str
    rating: float
    modules: int
    enrollments: int  # distinct learners with a non-rejected/cancelled enrollment
    completed: int
    completionRate: int


class CategoryStat(BaseModel):
    category: str
    enrolled: int
    rate: int


class UserCounts(BaseModel):
    learners: int
    trainers: int
    active: int
    inactive: int


class RecentUser(BaseModel):
    id: str
    name: str
    role: str
    status: str
    joinedAt: Optional[str] = None


class RecentEnrollment(BaseModel):
    id: str
    userId: str
    studentName: str
    courseId: str
    course: str
    date: str
    progress: int
    state: str


class ActivityRow(BaseModel):
    id: str
    at: str
    actor: str
    action: str
    targetType: str
    targetName: str = ""
    detail: str = ""


class VideoStats(BaseModel):
    videos: int
    watchers: int
    completedViews: int


class PerformanceBand(BaseModel):
    label: str
    count: int


class CertificateStats(BaseModel):
    issued: int = 0
    active: int = 0
    expired: int = 0
    revoked: int = 0


class PathStats(BaseModel):
    total: int = 0
    active: int = 0
    draft: int = 0
    archived: int = 0
    enrolledLearners: int = 0


class Dashboard(BaseModel):
    scope: str  # organization | institute | trainer | learner
    generatedAt: str
    overview: Overview
    enrollmentStates: dict
    monthly: List[MonthPoint]
    courses: List[CourseStat]
    categories: List[CategoryStat]
    users: UserCounts
    recentUsers: List[RecentUser]
    recentEnrollments: List[RecentEnrollment]
    activity: List[ActivityRow]
    videos: VideoStats
    performance: List[PerformanceBand] = []
    performanceLearners: int = 0
    certificates: CertificateStats = CertificateStats()
    learningPaths: PathStats = PathStats()
    unavailable: List[str]


def _month_keys(n: int) -> list[tuple[str, str]]:
    now = datetime.now(timezone.utc)
    out = []
    for i in range(n - 1, -1, -1):
        y, m = divmod(now.year * 12 + now.month - 1 - i, 12)
        out.append((f"{y}-{m + 1:02d}", MONTHS[m]))
    return out


async def _scope(member: dict) -> tuple[str, dict, dict, dict]:
    """(scope name, users filter, courses filter, enrollments filter) — all within the member's org."""
    org = org_scope(member)
    if member["role"] == LEARNER:
        return "learner", {**org, "id": member["id"]}, org, {**org, "userId": member["id"]}
    if member["role"] == TRAINER:
        cids = await db.courses.distinct("id", {**org, "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})
        uids = await db.enrollments.distinct("userId", {**org, "targetType": "course", "targetId": {"$in": cids}})
        return "trainer", {**org, "id": {"$in": uids}}, {**org, "id": {"$in": cids}}, {**org, "targetId": {"$in": cids}}
    if member["role"] == TRAINING_MANAGER and member.get("institute_id"):
        uq = institute_scope(member)
        uids = await db.users.distinct("id", uq)
        return "institute", uq, org, {**org, "userId": {"$in": uids}}
    return "organization", org, org, org


@router.get("", response_model=Dashboard)
async def dashboard(member: dict = Depends(current_member)):
    scope, uq, cq, eq = await _scope(member)
    eq = {**eq, "targetType": "course"}  # learning paths are still browser data
    org = org_scope(member)

    # Users
    user_rows = await db.users.aggregate([{"$match": uq}, {"$group": {"_id": {"role": "$role", "status": "$status"}, "n": {"$sum": 1}}}]).to_list(100)
    total_users = sum(r["n"] for r in user_rows)
    active_users = sum(r["n"] for r in user_rows if r["_id"].get("status") == "Active")
    users = UserCounts(learners=sum(r["n"] for r in user_rows if r["_id"].get("role") == LEARNER),
                       trainers=sum(r["n"] for r in user_rows if r["_id"].get("role") == TRAINER), active=active_users, inactive=total_users - active_users)
    recent_users = [] if scope == "learner" else [
        RecentUser(id=u["id"], name=u.get("name", ""), role=u.get("role", ""), status=u.get("status", ""), joinedAt=u.get("created_at") or u.get("joined"))
        for u in await db.users.find(uq, {"_id": 0, "id": 1, "name": 1, "role": 1, "status": 1, "created_at": 1, "joined": 1}).sort("created_at", -1).limit(5).to_list(5)]

    # Courses (learners: only courses they're enrolled in)
    if scope == "learner":
        cq = {**cq, "id": {"$in": await db.enrollments.distinct("targetId", eq)}}
    courses = await db.courses.find(cq, {"_id": 0, "id": 1, "name": 1, "category": 1, "status": 1, "instructor": 1, "gradient": 1, "rating": 1, "curriculum.id": 1}).to_list(2000)
    by_status = {s: sum(1 for c in courses if c.get("status") == s) for s in ("Published", "Draft")}

    # Enrollments — one row per (learner, course, state) so duplicate records never double count.
    states = {s: 0 for s in STATES}
    for r in await db.enrollments.aggregate([{"$match": eq}, {"$group": {"_id": "$state", "pairs": {"$addToSet": {"u": "$userId", "c": "$targetId"}}}},
                                             {"$project": {"n": {"$size": "$pairs"}}}]).to_list(10):
        states[r["_id"]] = r["n"]
    per_course = {r["_id"]: r for r in await db.enrollments.aggregate([
        {"$match": {**eq, "state": {"$in": ["Pending", "Approved", "Completed"]}}},
        {"$group": {"_id": "$targetId", "learners": {"$addToSet": "$userId"}, "done": {"$addToSet": {"$cond": [{"$eq": ["$state", "Completed"]}, "$userId", "$$REMOVE"]}}}},
        {"$project": {"n": {"$size": "$learners"}, "done": {"$size": "$done"}}}]).to_list(2000)}
    keys = _month_keys(12)
    since = keys[0][0]
    monthly_rows = await db.enrollments.aggregate([
        {"$match": {**eq, "requestedOn": {"$gte": since}}},
        {"$facet": {
            "req": [{"$group": {"_id": {"$substrCP": ["$requestedOn", 0, 7]}, "n": {"$sum": 1}}}],
            # completion month = the history entry that marked it completed (falls back to the request month)
            "done": [{"$match": {"state": "Completed"}},
                     {"$project": {"m": {"$substrCP": [{"$ifNull": [{"$let": {
                         "vars": {"h": {"$last": {"$filter": {"input": {"$ifNull": ["$history", []]}, "as": "h", "cond": {"$regexMatch": {"input": "$$h.action", "regex": "omplet"}}}}}},
                         "in": "$$h.at"}}, "$requestedOn"]}, 0, 7]}}},
                     {"$group": {"_id": "$m", "n": {"$sum": 1}}}],
        }}]).to_list(1)
    req = {r["_id"]: r["n"] for r in monthly_rows[0]["req"]} if monthly_rows else {}
    done = {r["_id"]: r["n"] for r in monthly_rows[0]["done"]} if monthly_rows else {}
    monthly = [MonthPoint(key=k, month=label, enrollments=req.get(k, 0), completions=done.get(k, 0)) for k, label in keys]

    course_stats = []
    for c in courses:
        pc = per_course.get(c["id"], {"n": 0, "done": 0})
        course_stats.append(CourseStat(id=c["id"], name=c.get("name", ""), category=c.get("category", ""), status=c.get("status", ""), instructor=c.get("instructor", ""),
                                       gradient=c.get("gradient", ""), rating=c.get("rating", 0) or 0, modules=len(c.get("curriculum") or []), enrollments=pc["n"],
                                       completed=pc["done"], completionRate=round(pc["done"] * 100 / pc["n"]) if pc["n"] else 0))
    course_stats.sort(key=lambda x: (-x.enrollments, x.name))
    cats: dict[str, list[int]] = {}
    for cs in course_stats:
        if cs.enrollments:
            a = cats.setdefault(cs.category or "Uncategorized", [0, 0])
            a[0] += cs.enrollments
            a[1] += cs.completed
    categories = sorted((CategoryStat(category=k, enrolled=v[0], rate=round(v[1] * 100 / v[0])) for k, v in cats.items()), key=lambda x: -x.rate)

    # Recent enrollments (names resolved within the org)
    recent = await db.enrollments.find({**eq, "state": {"$nin": ["Rejected", "Cancelled"]}}, {"_id": 0, "id": 1, "userId": 1, "targetId": 1, "requestedOn": 1, "progress": 1, "state": 1}) \
        .sort("requestedOn", -1).limit(5).to_list(5)
    names = {u["id"]: u["name"] for u in await db.users.find({**org, "id": {"$in": [r["userId"] for r in recent]}}, {"_id": 0, "id": 1, "name": 1}).to_list(5)}
    cnames = {c["id"]: c.get("name", "") for c in courses}
    if scope != "learner":
        cnames.update({c["id"]: c["name"] for c in await db.courses.find({**org, "id": {"$in": [r["targetId"] for r in recent]}}, {"_id": 0, "id": 1, "name": 1}).to_list(5)})
    recent_enr = [RecentEnrollment(id=r["id"], userId=r["userId"], studentName=names.get(r["userId"], "Unknown user"), courseId=r["targetId"], course=cnames.get(r["targetId"], "Removed course"),
                                   date=(r.get("requestedOn") or "")[:10], progress=r.get("progress", 0), state=r["state"]) for r in recent]

    # Activity — existing audit log, narrowed by scope
    aq: dict = {**org}
    if scope == "learner":
        aq["actor_id"] = member["id"]
    elif scope == "trainer":
        aq["$or"] = [{"target_type": "course", "target_id": {"$in": [c["id"] for c in courses]}}, {"actor_id": member["id"]}]
    elif scope == "institute":
        aq["$or"] = [{"actor_id": {"$in": await db.users.distinct("id", uq)}}, {"target_id": {"$in": await db.users.distinct("id", uq)}}]
    activity = [ActivityRow(id=a["id"], at=a.get("at", ""), actor=a.get("actor_name", ""), action=a.get("action", ""), targetType=a.get("target_type", ""),
                            targetName=a.get("target_name") or "", detail=a.get("detail") or "")
                for a in await db.audit_logs.find({**aq, "privileged": {"$ne": True}} if scope != "organization" else aq, {"_id": 0}).sort("ts", -1).limit(8).to_list(8)]

    # Video progress (per learner records)
    vq = {**org, "deleted": {"$ne": True}, "courseId": {"$in": [c["id"] for c in courses]}}
    vids = await db.videos.distinct("id", vq)
    pq = {**org, "videoId": {"$in": vids}}
    if scope == "learner":
        pq["userId"] = member["id"]
    elif scope == "institute":
        pq["userId"] = {"$in": await db.users.distinct("id", uq)}
    videos = VideoStats(videos=len(vids), watchers=len(await db.video_progress.distinct("userId", pq)), completedViews=await db.video_progress.count_documents({**pq, "completed": True}))

    # Learner performance — average of each learner's best evaluated result per exam (published, non-draft exams in scope)
    course_ids = [c["id"] for c in courses]
    learner_ids = await db.users.distinct("id", {**uq, "role": LEARNER})
    exams = {e["id"]: e for e in await db.exams.find({**org, "deleted": {"$ne": True}, "courseId": {"$in": course_ids}, "status": {"$ne": "Draft"}}, {"_id": 0}).to_list(2000)}
    best: dict[tuple[str, str], int] = {}
    async for a in db.exam_attempts.find({**org, "deleted": {"$ne": True}, "examId": {"$in": list(exams)}, "userId": {"$in": learner_ids}, "status": "Submitted"}, {"_id": 0}):
        r = exam_result(exams[a["examId"]], a)
        if r["evaluated"]:
            k = (a["userId"], a["examId"])
            best[k] = max(best.get(k, 0), r["percent"])
    per_learner: dict[str, list[int]] = {}
    for (uid, _), v in best.items():
        per_learner.setdefault(uid, []).append(v)
    avgs = [sum(v) / len(v) for v in per_learner.values()]
    performance = [PerformanceBand(label=label, count=sum(1 for a in avgs if lo <= a < hi)) for label, lo, hi in
                   (("85–100%", 85, 101), ("70–84%", 70, 85), ("50–69%", 50, 70), ("Below 50%", 0, 50))]

    # Certificates (Phase 7B) for learners/courses in scope
    cert_q: dict = {**org, "deleted": {"$ne": True}}
    if scope != "organization":
        cert_q["userId"] = {"$in": await db.users.distinct("id", uq)}
    if scope == "trainer":
        cert_q["targetId"] = {"$in": course_ids}
    today = today_iso()
    certs = await db.certificates.find(cert_q, {"_id": 0, "revoked": 1, "expiresAt": 1}).to_list(50000)
    revoked = sum(1 for c in certs if c.get("revoked"))
    expired = sum(1 for c in certs if not c.get("revoked") and c.get("expiresAt") and c["expiresAt"] < today)
    cert_stats = CertificateStats(issued=len(certs), revoked=revoked, expired=expired, active=len(certs) - revoked - expired)

    # Learning paths (learners: only paths they're enrolled in)
    path_q: dict = {**org, "deleted": {"$ne": True}}
    if scope == "learner":
        path_q.update({"status": {"$ne": "Draft"}, "enrollments.userId": member["id"]})
    paths = await db.learning_paths.find(path_q, {"_id": 0, "status": 1, "enrollments.userId": 1}).to_list(2000)
    scoped_users = None if scope == "organization" else set(await db.users.distinct("id", uq))
    path_learners = {e["userId"] for p in paths for e in p.get("enrollments", []) if scoped_users is None or e["userId"] in scoped_users}
    path_stats = PathStats(total=len(paths), active=sum(1 for p in paths if p.get("status") == "Active"), draft=sum(1 for p in paths if p.get("status") == "Draft"),
                           archived=sum(1 for p in paths if p.get("status") == "Archived"), enrolledLearners=len(path_learners))

    return Dashboard(
        scope=scope, generatedAt=datetime.now(timezone.utc).isoformat(),
        overview=Overview(totalUsers=total_users, activeUsers=active_users, totalCourses=len(courses), publishedCourses=by_status["Published"], draftCourses=by_status["Draft"],
                          totalEnrollments=sum(states.values()), activeEnrollments=states["Approved"], completedEnrollments=states["Completed"], pendingApprovals=states["Pending"]),
        enrollmentStates=states, monthly=monthly, courses=course_stats[:50], categories=categories, users=users, recentUsers=recent_users,
        recentEnrollments=recent_enr, activity=activity, videos=videos,
        performance=performance, performanceLearners=len(avgs), certificates=cert_stats, learningPaths=path_stats,
        unavailable=[],
    )
