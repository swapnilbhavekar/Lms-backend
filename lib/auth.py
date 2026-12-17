"""LMS access control: role catalogue, the signed-in member dependency, permission checks,
tenant scoping and audit logging. Identity (passwords, sessions, reset) is Emergent-managed
Clerk; the LMS `users` collection owns role, organization, institute and status."""
import os
import time
import uuid
from datetime import datetime, timezone

import requests
from fastapi import Depends, HTTPException, Request
from pymongo.errors import DuplicateKeyError
from starlette.concurrency import run_in_threadpool

try:
    from backend.clerk_auth import require_user
except ModuleNotFoundError:
    from clerk_auth import require_user
from lib.db import db

ALL = ["users.view", "users.manage", "users.import", "roles.manage", "groups.manage", "courses.view", "courses.manage",
       "enrollments.manage", "exams.manage", "attendance.mark", "reports.view", "settings.manage"]
SUPER_ADMIN, ORG_ADMIN, TRAINING_MANAGER, TRAINER, LEARNER, REPORTING_MANAGER = (
    "Super Admin", "Organization Admin", "Training Manager", "Trainer", "Employee/Student", "Reporting Manager")

# System roles are code (ship with every deploy); custom roles are per-organization data.
SYSTEM_ROLES = [
    {"id": "role-super", "name": SUPER_ADMIN, "description": "Full platform access across every organization.", "permissions": ALL},
    {"id": "role-org", "name": ORG_ADMIN, "description": "Runs the organization — users, settings, courses and reports.", "permissions": ALL},
    {"id": "role-tm", "name": TRAINING_MANAGER, "description": "Plans programs, manages courses, enrollments and learner groups. Acts as Institute Admin when assigned to an institute.",
     "permissions": ["users.view", "groups.manage", "courses.view", "courses.manage", "enrollments.manage", "exams.manage", "reports.view"]},
    {"id": "role-trainer", "name": TRAINER, "description": "Delivers courses, runs live sessions and evaluates learners.", "permissions": ["courses.view", "exams.manage", "attendance.mark"]},
    {"id": "role-student", "name": LEARNER, "description": "Learner / employee / student — studies enrolled courses.", "permissions": ["courses.view"]},
    {"id": "role-rm", "name": REPORTING_MANAGER, "description": "Read-only insight into users, courses and reports.", "permissions": ["users.view", "courses.view", "reports.view"]},
]
SYSTEM_BY_NAME = {r["name"]: r for r in SYSTEM_ROLES}
ADMIN_ROLES = {SUPER_ADMIN, ORG_ADMIN}
STAFF_ROLES = {SUPER_ADMIN, ORG_ADMIN, TRAINING_MANAGER, REPORTING_MANAGER, TRAINER}
DEFAULT_ORG_ID = "org-default"

ENV = "live" if os.environ.get("CLERK_PUBLISHABLE_KEY", "").startswith("pk_live_") else "preview"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _clerk_profile(clerk_id: str) -> tuple[list[str], str]:
    """Verified emails and display name of a Clerk user (one lookup on first sign-in only)."""
    r = requests.get(f"https://api.clerk.com/v1/users/{clerk_id}", timeout=10,
                     headers={"Authorization": f"Bearer {os.environ['CLERK_SECRET_KEY']}", "User-Agent": "emergent-app"})
    r.raise_for_status()
    data = r.json()
    emails = [e["email_address"].lower() for e in data.get("email_addresses", []) if (e.get("verification") or {}).get("status") == "verified"]
    return emails, " ".join(x for x in [data.get("first_name"), data.get("last_name")] if x).strip()


async def permissions_for(member: dict) -> list[str]:
    role = member.get("role")
    if role in SYSTEM_BY_NAME:
        return SYSTEM_BY_NAME[role]["permissions"]
    custom = await db.roles.find_one({"name": role, "org_id": member.get("org_id")}, {"_id": 0, "permissions": 1})
    return (custom or {}).get("permissions", ["courses.view"])


async def current_member(user: dict = Depends(require_user)) -> dict:
    """The signed-in LMS member. First sign-in links the Clerk identity to the LMS user with the
    same verified email (accounts are created by admins); ADMIN_EMAIL bootstraps the Super Admin."""
    clerk_id = user["user_id"]
    member = await db.users.find_one({"clerk_id": clerk_id}, {"_id": 0})
    if member is None:
        emails, clerk_name = await run_in_threadpool(_clerk_profile, clerk_id)
        member = await db.users.find_one({"email": {"$in": emails}, "clerk_id": {"$in": [None, "", clerk_id]}}, {"_id": 0}) if emails else None
        admins = {e.strip().lower() for e in os.environ.get("ADMIN_EMAIL", "").split(",") if e.strip()}
        if member is None and emails and set(emails) & admins:
            email = next(e for e in emails if e in admins)
            member = {"id": new_id("usr"), "name": email.split("@")[0].replace(".", " ").title(), "email": email, "phone": "", "role": SUPER_ADMIN,
                      "department": "Administration", "status": "Active", "joined": datetime.now().strftime("%d %b %Y"), "courses": 0,
                      "org_id": DEFAULT_ORG_ID, "institute_id": None, "created_at": now_iso(), "updated_at": now_iso(), "created_by": "system", "updated_by": "system"}
            try:
                await db.users.insert_one(dict(member))
            except DuplicateKeyError:  # a parallel request created/linked it first
                member = await db.users.find_one({"$or": [{"clerk_id": clerk_id}, {"email": email}]}, {"_id": 0})
            if member:
                member.pop("_id", None)
        if member is None and emails:
            # Self sign-up with an email no admin added: create a Learner record awaiting approval
            # (Suspended, no privileges). An admin reviews it in User Management, sets the role and activates it.
            email = emails[0]
            member = {"id": new_id("usr"), "name": clerk_name or email.split("@")[0].replace(".", " ").title(), "email": email, "phone": "",
                      "role": LEARNER, "department": "", "status": "Suspended", "pending_approval": True, "joined": datetime.now().strftime("%d %b %Y"),
                      "courses": 0, "org_id": DEFAULT_ORG_ID, "institute_id": None, "clerk_id": clerk_id, "env": ENV,
                      "created_at": now_iso(), "updated_at": now_iso(), "created_by": "self-signup", "updated_by": "self-signup"}
            try:
                await db.users.insert_one(dict(member))
                await audit(member, "Self sign-up (awaiting approval)", "user", member["id"], member["name"], email, org_id=DEFAULT_ORG_ID)
            except DuplicateKeyError:  # parallel first request already created/linked this email
                member = await db.users.find_one({"$or": [{"clerk_id": clerk_id}, {"email": email}]}, {"_id": 0})
            if member:
                member.pop("_id", None)
        if member is None:
            raise HTTPException(status_code=403, detail="No LMS account exists for this email. Ask your administrator to add you.")
        if member.get("clerk_id") and member["clerk_id"] != clerk_id:
            raise HTTPException(status_code=403, detail="This email is already linked to another sign-in account.")
        updates = {"clerk_id": clerk_id, "env": ENV, "updated_at": now_iso()}
        if member.get("status") == "Invited":
            updates["status"] = "Active"
        await db.users.update_one({"id": member["id"]}, {"$set": updates})
        member.update(updates)
    if member.get("status") == "Suspended":
        raise HTTPException(status_code=403, detail="Your account is waiting for administrator approval. You'll get access once an admin activates it."
                            if member.get("pending_approval") else "Your account is deactivated. Contact your administrator.")
    member["permissions"] = await permissions_for(member)
    member["session_id"] = user.get("session_id")
    return member


def require_perm(*perms: str):
    async def check(member: dict = Depends(current_member)) -> dict:
        if not all(p in member["permissions"] for p in perms):
            raise HTTPException(status_code=403, detail="You don't have permission for this action.")
        return member
    return check


def org_scope(member: dict) -> dict:
    """Mongo filter for organization-owned records. Always derived from the session."""
    return {"org_id": member["org_id"]}


def institute_scope(member: dict) -> dict:
    """Institute admins (Training Managers assigned to an institute) see only their institute."""
    scope = org_scope(member)
    if member["role"] == TRAINING_MANAGER and member.get("institute_id"):
        scope["institute_id"] = member["institute_id"]
    return scope


async def audit(member: dict | None, action: str, target_type: str, target_id: str | None = None, target_name: str = "", detail: str = "",
                request: Request | None = None, org_id: str | None = None):
    await db.audit_logs.insert_one({
        "id": new_id("aud"), "org_id": org_id or (member or {}).get("org_id"), "actor_id": (member or {}).get("id"),
        "actor_name": (member or {}).get("name", "system"), "actor_role": (member or {}).get("role"), "action": action,
        "target_type": target_type, "target_id": target_id, "target_name": target_name, "detail": detail,
        "privileged": (member or {}).get("role") == SUPER_ADMIN, "ip": (request.client.host if request and request.client else None),
        "at": now_iso(), "ts": time.time(),
    })
