"""Shared Mongo handle — import `client`/`db` from here (server.py, routers, seed.py)."""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ASCENDING, DESCENDING, IndexModel

load_dotenv(Path(__file__).parent.parent / ".env")

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]

logger = logging.getLogger(__name__)

# One entry per collection: every field a route filters, sorts, or dedupes on. Applied by ensure_indexes() at startup.
INDEXES: dict[str, list[IndexModel]] = {
    "status_checks": [IndexModel([("timestamp", DESCENDING)], name="timestamp_desc")],
    "users": [
        IndexModel([("id", ASCENDING)], unique=True, name="id_unique"),
        IndexModel([("email", ASCENDING)], unique=True, name="email_unique"),
        IndexModel([("clerk_id", ASCENDING)], name="clerk_id"),
        IndexModel([("org_id", ASCENDING), ("role", ASCENDING), ("status", ASCENDING)], name="org_role_status"),
        IndexModel([("org_id", ASCENDING), ("institute_id", ASCENDING)], name="org_institute"),
        IndexModel([("org_id", ASCENDING), ("created_at", DESCENDING)], name="org_created"),
    ],
    "roles": [IndexModel([("id", ASCENDING)], unique=True, name="id_unique"), IndexModel([("org_id", ASCENDING), ("name", ASCENDING)], unique=True, name="org_name_unique")],
    "organizations": [IndexModel([("id", ASCENDING)], unique=True, name="id_unique"), IndexModel([("name", ASCENDING)], name="name")],
    "institutes": [
        IndexModel([("id", ASCENDING)], unique=True, name="id_unique"),
        IndexModel([("org_id", ASCENDING), ("code", ASCENDING)], unique=True, name="org_code_unique"),
        IndexModel([("org_id", ASCENDING), ("learnerIds", ASCENDING)], name="org_learners"),
    ],
    "groups": [
        IndexModel([("id", ASCENDING)], unique=True, name="id_unique"),
        IndexModel([("org_id", ASCENDING), ("institute_id", ASCENDING), ("name", ASCENDING)], name="org_inst_name"),
        IndexModel([("org_id", ASCENDING), ("memberIds", ASCENDING)], name="org_members"),
    ],
    "enrollments": [
        IndexModel([("id", ASCENDING)], unique=True, name="id_unique"),
        IndexModel([("org_id", ASCENDING), ("requestedOn", DESCENDING)], name="org_requested"),
        IndexModel([("org_id", ASCENDING), ("userId", ASCENDING), ("targetType", ASCENDING), ("targetId", ASCENDING), ("state", ASCENDING)], name="org_user_target_state"),
        IndexModel([("org_id", ASCENDING), ("targetId", ASCENDING), ("state", ASCENDING)], name="org_target_state"),
    ],
    "audit_logs": [IndexModel([("org_id", ASCENDING), ("ts", DESCENDING)], name="org_ts"), IndexModel([("actor_id", ASCENDING), ("ts", DESCENDING)], name="actor_ts")],
    "courses": [
        IndexModel([("id", ASCENDING)], unique=True, name="id_unique"),
        IndexModel([("created", DESCENDING)], name="created_desc"),
        IndexModel([("org_id", ASCENDING), ("created", DESCENDING)], name="org_created"),
        IndexModel([("org_id", ASCENDING), ("category", ASCENDING)], name="org_category"),
    ],
    "course_content": [IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], unique=True, name="org_course_unique")],
    "files": [IndexModel([("id", ASCENDING)], unique=True, name="id_unique"), IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], name="org_course")],
    "videos": [
        IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique"),
        IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING), ("lessonId", ASCENDING)], name="org_course_lesson"),
        IndexModel([("org_id", ASCENDING), ("fileId", ASCENDING)], name="org_file"),
    ],
    "assignments": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique"), IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], name="org_course")],
    "assignment_submissions": [
        IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique"),
        IndexModel([("org_id", ASCENDING), ("assignmentId", ASCENDING), ("userId", ASCENDING), ("attemptNo", ASCENDING)], name="org_assignment_user_attempt"),
    ],
    "exams": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique"), IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], name="org_course")],
    "exam_attempts": [
        IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique"),
        IndexModel([("org_id", ASCENDING), ("examId", ASCENDING), ("userId", ASCENDING), ("status", ASCENDING)], name="org_exam_user_status"),
    ],
    "question_bank": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique"), IndexModel([("org_id", ASCENDING), ("categoryId", ASCENDING)], name="org_category")],
    "question_categories": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "live_sessions": [
        IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique"),
        IndexModel([("org_id", ASCENDING), ("date", ASCENDING), ("time", ASCENDING)], name="org_date_time"),
        IndexModel([("org_id", ASCENDING), ("trainerUserId", ASCENDING), ("date", ASCENDING)], name="org_trainer_date"),
        IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], name="org_course"),
    ],
    "video_progress": [IndexModel([("org_id", ASCENDING), ("userId", ASCENDING), ("videoId", ASCENDING)], unique=True, name="org_user_video_unique")],
    "lesson_progress": [
        IndexModel([("org_id", ASCENDING), ("userId", ASCENDING), ("courseId", ASCENDING), ("lessonId", ASCENDING)], unique=True, name="org_user_course_lesson_unique"),
        IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], name="org_course"),
    ],
    "cert_templates": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "learning_paths": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "attendance_rules": [IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], unique=True, name="org_course_unique")],
    "attendance_meta": [IndexModel([("org_id", ASCENDING), ("sessionId", ASCENDING)], unique=True, name="org_session_unique")],
    "notifications": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "discussions": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "discussion_replies": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "feedback_forms": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "feedback_responses": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "trainer_profiles": [IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique")],
    "enrollment_settings": [IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], unique=True, name="org_course_unique")],
    "cert_rules": [IndexModel([("org_id", ASCENDING), ("courseId", ASCENDING)], unique=True, name="org_course_unique")],
    "certificates": [
        IndexModel([("certId", ASCENDING)], unique=True, name="cert_id_unique"),
        IndexModel([("org_id", ASCENDING), ("id", ASCENDING)], unique=True, name="org_id_unique"),
        IndexModel([("org_id", ASCENDING), ("userId", ASCENDING), ("targetId", ASCENDING)], name="org_user_target"),
    ],
    "course_categories": [
        IndexModel([("id", ASCENDING)], unique=True, name="id_unique"),
        IndexModel([("org_id", ASCENDING), ("name", ASCENDING)], unique=True, name="org_name_unique"),
    ],
}


async def ensure_indexes() -> None:
    for collection, models in INDEXES.items():
        for model in models:  # one at a time so a bad spec skips only itself
            try:
                await db[collection].create_indexes([model])
            except Exception as exc:  # never block boot on an index; the log line names what to fix
                logger.error("ensure_indexes(%s.%s): %s", collection, model.document["name"], exc)
