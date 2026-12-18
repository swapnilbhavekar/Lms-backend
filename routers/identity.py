"""Session, users, roles and audit APIs. Every query is scoped to the caller's organization
(from the session, never the request); Super Admin actions are flagged in the audit log."""
import logging
import os
import re
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo
from html import escape

import httpx
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from lib.auth import (ADMIN_ROLES, ALL, ENV, LEARNER, ORG_ADMIN, SUPER_ADMIN, TRAINER, SYSTEM_BY_NAME, SYSTEM_ROLES, audit, current_member,
                      new_id, now_iso, org_scope, require_perm)
from emailer import EMAIL_FROM_NAME, send_email
from lib.notify_email import BRAND, app_url, notify_user
from lib.dates import today_iso
from lib.db import db
from models.phase1 import (AuditOut, AuditPage, PasswordResetOut, ImportResult, MeOut, ProfileUpdate, RoleIn, RoleOut, RoleUpdate, UserIn, UserOut, UserPage,
                           UserUpdate)

router = APIRouter(tags=["identity"])
# The first publish copies preview users to Live; they can't sign in there, so lists use this env's people.
IN_ENV = {"env": {"$in": [ENV, None]}}
logger = logging.getLogger(__name__)
HIDE = {"_id": 0}


def _out(u: dict) -> dict:
    return UserOut(**{k: u.get(k) for k in UserOut.model_fields if u.get(k) is not None}).model_dump()


# ---------------------------------------------------------------- session
@router.get("/me", response_model=MeOut)
async def me(member: dict = Depends(current_member)):
    org = await db.organizations.find_one({"id": member["org_id"]}, HIDE) or {}
    extra = (await db.users.find_one({"org_id": member["org_id"], "id": member["id"]}, {"_id": 0, "profileExtra": 1}) or {}).get("profileExtra")
    return {**_out(member), "org_id": member["org_id"], "org_name": org.get("name", ""), "org_type": org.get("type", ""), "permissions": member["permissions"],
            "profileExtra": extra}


@router.put("/me", response_model=UserOut)
async def update_profile(body: ProfileUpdate, request: Request, member: dict = Depends(current_member)):
    changes = body.model_dump(exclude_none=True)
    if "profileExtra" in changes:  # extra fields: learners only, own record (id/org from the session), no future birth date
        if member["role"] != LEARNER:
            raise HTTPException(status_code=403, detail="Extra profile fields are available to learners only.")
        if changes["profileExtra"]["dob"] and changes["profileExtra"]["dob"] > today_iso():
            raise HTTPException(status_code=422, detail="Date of birth can't be in the future.")
    if changes:
        await db.users.update_one({"id": member["id"]}, {"$set": {**changes, "updated_at": now_iso(), "updated_by": member["id"]}})
        await audit(member, "Profile updated", "user", member["id"], member["name"], ", ".join(changes), request)
    return _out({**member, **changes})


@router.post("/auth/session", status_code=204)
async def record_login(request: Request, member: dict = Depends(current_member)):
    """Called once after Clerk sign-in so logins appear in the audit log."""
    await audit(member, "Signed in", "session", member.get("session_id"), member["name"], request=request)


@router.post("/auth/logout", status_code=204)
async def record_logout(request: Request, member: dict = Depends(current_member)):
    """Clerk revokes the session client-side (signOut); this records the logout."""
    await audit(member, "Signed out", "session", member.get("session_id"), member["name"], request=request)


# ---------------------------------------------------------------- users
def _check_grantable(member: dict, perms: list) -> None:
    """Privilege-escalation guard: below Super Admin, nobody can grant permissions they don't hold themselves."""
    if member["role"] != SUPER_ADMIN and set(perms) - set(member["permissions"]):
        raise HTTPException(status_code=403, detail="You can't grant permissions you don't have yourself.")


async def _check_role(member: dict, role: str):
    if role in (SUPER_ADMIN, ORG_ADMIN) and member["role"] != SUPER_ADMIN:
        raise HTTPException(status_code=403, detail=f"Only a Super Admin can grant the {role} role.")
    if role in SYSTEM_BY_NAME:
        _check_grantable(member, SYSTEM_BY_NAME[role]["permissions"])
        return
    custom = await db.roles.find_one({"name": role, **org_scope(member)}, {"_id": 0, "permissions": 1})
    if not custom:
        raise HTTPException(status_code=422, detail=f"Unknown role “{role}”.")
    _check_grantable(member, custom.get("permissions") or [])


@router.get("/users", response_model=UserPage)
async def list_users(member: dict = Depends(current_member), page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=1000),
                     search: str = "", role: str = "", status: str = ""):
    q: dict = {**org_scope(member), **IN_ENV}
    limited = "users.view" not in member["permissions"]
    if limited:
        if member["role"] == TRAINER:
            # Trainers: themselves + learners enrolled in their assigned courses (same assignment rule as
            # lib/course_access and the trainer-scoped /enrollments list). Identity comes from the session only.
            cids = await db.courses.distinct("id", {**org_scope(member), "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})
            learner_ids = await db.enrollments.distinct("userId", {**org_scope(member), "targetType": "course", "targetId": {"$in": cids}}) if cids else []
            q["$or"] = [{"id": member["id"]}, {"id": {"$in": learner_ids}, "role": LEARNER}]
        else:
            # Learners (and other roles without users.view): themselves + staff, with staff contact details removed below.
            q["$or"] = [{"id": member["id"]}, {"role": {"$ne": LEARNER}}]
    if search:
        rx = {"$regex": re.escape(search), "$options": "i"}
        q.setdefault("$and", []).append({"$or": [{"name": rx}, {"email": rx}, {"department": rx}]})
    if role:
        q["role"] = role
    if status:
        q["status"] = status
    total = await db.users.count_documents(q)
    docs = await db.users.find(q, HIDE).sort("created_at", -1).skip((page - 1) * size).limit(size).to_list(size)
    if limited:
        # Minimum fields for other people: trainers keep their learners' email (shown in Learner Progress) but never
        # phone; everyone else gets no email/phone for other users.
        keep_email = member["role"] == TRAINER
        docs = [d if d["id"] == member["id"] else {**d, "phone": "", "email": d.get("email", "") if keep_email else ""} for d in docs]
    return {"items": [_out(d) for d in docs], "total": total, "page": page, "size": size}


async def _create(body: UserIn, member: dict) -> dict:
    await _check_role(member, body.role)
    email = body.email.lower()
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=409, detail=f"A user with {email} already exists.")
    org_id = member["org_id"]
    if body.org_id and body.org_id != org_id:
        if member["role"] != SUPER_ADMIN:
            raise HTTPException(status_code=403, detail="You can only create users in your own organization.")
        if not await db.organizations.find_one({"id": body.org_id}):
            raise HTTPException(status_code=404, detail="Organization not found")
        org_id = body.org_id
    uid = body.id if body.id and not await db.users.find_one({"id": body.id}) else new_id("usr")
    doc = {**body.model_dump(exclude={"org_id"}), "id": uid, "email": email, "joined": datetime.now().strftime("%d %b %Y"), "courses": 0,
           "org_id": org_id, "institute_id": None, "clerk_id": None,
           "created_at": now_iso(), "updated_at": now_iso(), "created_by": member["id"], "updated_by": member["id"]}
    await db.users.insert_one(dict(doc))
    return doc


@router.post("/users", response_model=UserOut, status_code=201)
async def create_user(body: UserIn, request: Request, member: dict = Depends(require_perm("users.manage"))):
    doc = await _create(body, member)
    await audit(member, "User created", "user", doc["id"], doc["name"], f"{doc['role']} · {doc['department']}", request, org_id=doc["org_id"])
    return _out(doc)


@router.post("/users/import", response_model=ImportResult)
async def import_users(rows: List[UserIn], request: Request, member: dict = Depends(require_perm("users.import"))):
    """CSV import: the browser parses the file; each row is validated and created here."""
    if len(rows) > 2000:
        raise HTTPException(status_code=422, detail="Import at most 2,000 rows at a time.")
    created, skipped = [], []
    for i, row in enumerate(rows):
        try:
            created.append(_out(await _create(row, member)))
        except HTTPException as exc:
            skipped.append({"row": i + 1, "email": row.email, "reason": exc.detail})
    await audit(member, "Bulk import", "user", None, f"{len(created)} users", f"{len(skipped)} skipped", request)
    return {"created": created, "skipped": skipped}


@router.get("/users/{user_id}", response_model=UserOut)
async def get_user(user_id: str, member: dict = Depends(current_member)):
    if user_id != member["id"] and "users.view" not in member["permissions"]:
        raise HTTPException(status_code=404, detail="User not found")
    doc = await db.users.find_one({"id": user_id, **org_scope(member)}, HIDE)
    if not doc:
        raise HTTPException(status_code=404, detail="User not found")
    return _out(doc)


@router.put("/users/{user_id}", response_model=UserOut)
async def update_user(user_id: str, body: UserUpdate, request: Request, member: dict = Depends(require_perm("users.manage"))):
    target = await db.users.find_one({"id": user_id, **org_scope(member)}, HIDE)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target["role"] == SUPER_ADMIN and member["role"] != SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only a Super Admin can change a Super Admin account.")
    changes = body.model_dump(exclude_none=True)
    if "email" in changes:
        changes["email"] = changes["email"].lower()
        if changes["email"] != target["email"]:
            if await db.users.find_one({"email": changes["email"]}):
                raise HTTPException(status_code=409, detail="Another user already has this email.")
            if target.get("clerk_id"):
                raise HTTPException(status_code=422, detail="This person has already signed in; their email is managed by their sign-in account.")
    if "role" in changes and changes["role"] != target["role"]:
        if user_id == member["id"]:
            raise HTTPException(status_code=422, detail="You can't change your own role.")
        await _check_role(member, changes["role"])
        if target["role"] in ADMIN_ROLES and changes["role"] not in ADMIN_ROLES and await db.users.count_documents(
                {**org_scope(member), **IN_ENV, "role": {"$in": list(ADMIN_ROLES)}, "status": "Active"}) <= 1:
            raise HTTPException(status_code=409, detail="Keep at least one active administrator.")
    if changes.get("status") == "Suspended" and user_id == member["id"]:
        raise HTTPException(status_code=422, detail="You can't deactivate your own account.")
    extra = {"pending_approval": False} if changes.get("status") == "Active" and target.get("pending_approval") else {}
    await db.users.update_one({"id": user_id}, {"$set": {**changes, **extra, "updated_at": now_iso(), "updated_by": member["id"]}})
    if "role" in changes and changes["role"] != target["role"]:
        await audit(member, "Role changed", "user", user_id, target["name"], f"{target['role']} → {changes['role']}", request)
        org_name = (await db.organizations.find_one({"id": member["org_id"]}, {"_id": 0, "name": 1}) or {}).get("name", "")
        await notify_user(org_scope(member), user_id, key=f"role-{user_id}-{changes['role']}-{int(time.time() // 60)}",
                          subject=f"Your {BRAND} role has been updated", heading="Your account role was updated",
                          intro=f"An administrator has assigned you a new role{(' in ' + org_name) if org_name else ''}.",
                          details=[("New role", changes["role"]), ("Organization", org_name)],
                          cta_label=f"Sign in to {BRAND}", url=app_url(request, "/login"))
    if "status" in changes and changes["status"] != target["status"]:
        label = "Sign-up approved" if extra else ("User deactivated" if changes["status"] == "Suspended" else "User reactivated")
        await audit(member, label, "user", user_id, target["name"], request=request)
    other = set(changes) - {"role", "status", "courses"}
    if other:
        await audit(member, "User updated", "user", user_id, target["name"], ", ".join(sorted(other)), request)
    return _out({**target, **changes})


# ---------------------------------------------------------------- roles
@router.get("/roles", response_model=List[RoleOut])
async def list_roles(member: dict = Depends(current_member)):
    custom = await db.roles.find(org_scope(member), HIDE).sort("created_at", 1).to_list(200)
    return [{**r, "system": True} for r in SYSTEM_ROLES] + [{**r, "system": False} for r in custom]


async def _role_name_taken(name: str, member: dict, exclude_id: str | None = None) -> bool:
    """Role names are unique per organization, ignoring case and surrounding spaces (system names included)."""
    if name.lower() in {n.lower() for n in SYSTEM_BY_NAME}:
        return True
    q = {"name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}, **org_scope(member)}
    if exclude_id:
        q["id"] = {"$ne": exclude_id}
    return bool(await db.roles.find_one(q, {"_id": 1}))


def _clean_name(name: str) -> str:
    name = " ".join(name.split())
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Role name must be at least 2 characters.")
    return name


def _valid_perms(perms: Optional[List[str]]):
    if perms is not None and set(perms) - set(ALL):
        raise HTTPException(status_code=422, detail="Unknown permission.")


@router.post("/roles", response_model=RoleOut, status_code=201)
async def create_role(body: RoleIn, request: Request, member: dict = Depends(require_perm("roles.manage"))):
    _valid_perms(body.permissions)
    _check_grantable(member, body.permissions or [])
    name = _clean_name(body.name)
    if await _role_name_taken(name, member):
        raise HTTPException(status_code=409, detail="A role with this name already exists.")
    doc = {**body.model_dump(), "name": name, "description": body.description.strip(), "permissions": sorted(set(body.permissions or [])), "id": new_id("role"), "org_id": member["org_id"], "created_at": now_iso(), "updated_at": now_iso(),
           "created_by": member["id"], "updated_by": member["id"]}
    await db.roles.insert_one(dict(doc))
    await audit(member, "Role created", "role", doc["id"], doc["name"], request=request)
    return {**doc, "system": False}


@router.put("/roles/{role_id}", response_model=RoleOut)
async def update_role(role_id: str, body: RoleUpdate, request: Request, member: dict = Depends(require_perm("roles.manage"))):
    role = await db.roles.find_one({"id": role_id, **org_scope(member)}, HIDE)
    if not role:
        raise HTTPException(status_code=403 if role_id in {r["id"] for r in SYSTEM_ROLES} else 404, detail="System roles can't be edited." if role_id in {r["id"] for r in SYSTEM_ROLES} else "Role not found")
    _valid_perms(body.permissions)
    if body.permissions is not None:
        _check_grantable(member, body.permissions)
    changes = body.model_dump(exclude_none=True)
    if "permissions" in changes:
        changes["permissions"] = sorted(set(changes["permissions"]))
    if "description" in changes:
        changes["description"] = changes["description"].strip()
    if "name" in changes:
        changes["name"] = _clean_name(changes["name"])
        if changes["name"] == role["name"]:
            changes.pop("name")
    if "name" in changes:
        if await _role_name_taken(changes["name"], member, exclude_id=role_id):
            raise HTTPException(status_code=409, detail="A role with this name already exists.")
        await db.users.update_many({"role": role["name"], **org_scope(member)}, {"$set": {"role": changes["name"]}})
    await db.roles.update_one({"id": role_id}, {"$set": {**changes, "updated_at": now_iso(), "updated_by": member["id"]}})
    await audit(member, "Role updated", "role", role_id, changes.get("name", role["name"]), ", ".join(changes), request)
    return {**role, **changes, "system": False}


@router.delete("/roles/{role_id}", status_code=204)
async def delete_role(role_id: str, request: Request, member: dict = Depends(require_perm("roles.manage"))):
    role = await db.roles.find_one({"id": role_id, **org_scope(member)}, HIDE)
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    if await db.users.count_documents({"role": role["name"], **org_scope(member)}):
        raise HTTPException(status_code=409, detail="Reassign the users holding this role first.")
    await db.roles.delete_one({"id": role_id})
    await audit(member, "Role deleted", "role", role_id, role["name"], request=request)


# ---------------------------------------------------------------- audit
RESET_ACTION = "Password reset requested"
_EMAIL_RX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _reset_email_html(name: str, sign_in_url: str | None) -> str:
    link = (f'<p style="margin:20px 0"><a href="{escape(sign_in_url)}" style="background:#4f46e5;color:#ffffff;padding:10px 18px;'
            f'border-radius:8px;text-decoration:none;font-weight:bold">Open the sign-in page</a></p>') if sign_in_url else ""
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td style="padding:24px;font-family:Arial,sans-serif;color:#0f172a">'
            f'<h2 style="margin:0 0 12px;font-size:18px">Reset your {escape(EMAIL_FROM_NAME)} password</h2>'
            f'<p>Hi {escape(name)},</p>'
            f'<p>An administrator has started a password reset for your account. For your security you have been signed out on all devices.</p>'
            f'<p><strong>To choose a new password:</strong></p>'
            f'<ol style="padding-left:20px;line-height:1.6"><li>Open the {escape(EMAIL_FROM_NAME)} sign-in page.</li>'
            f'<li>Enter this email address and select <strong>Forgot password?</strong></li>'
            f'<li>We will email you a verification code. Enter it on the sign-in page, then choose a new password.</li></ol>'
            f'{link}'
            f'<p style="font-size:13px;color:#475569">If you didn\'t expect this, contact your administrator.</p>'
            f'<p style="font-size:12px;color:#94a3b8;margin-top:24px">Sent by {escape(EMAIL_FROM_NAME)}. We never ask for your password by email.</p>'
            f'</td></tr></table>')


@router.post("/users/{user_id}/password-reset", response_model=PasswordResetOut)
async def reset_password(user_id: str, request: Request, member: dict = Depends(require_perm("users.manage"))):
    """Admin-initiated recovery through Clerk: marks the password for reset (Clerk then requires email-code
    verification and a new password at next sign-in) and revokes all sessions, then emails the user's own
    registered address with instructions. No password is read or set here."""
    target = await db.users.find_one({"id": user_id, **org_scope(member), **IN_ENV}, HIDE)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target["role"] in (SUPER_ADMIN, ORG_ADMIN) and member["role"] != SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only a Super Admin can reset an administrator's password.")
    email = (target.get("email") or "").strip().lower()
    if not _EMAIL_RX.match(email):
        raise HTTPException(status_code=422, detail="This user has no valid email address on file. Add one before resetting the password.")
    if not target.get("clerk_id"):
        raise HTTPException(status_code=422, detail="This user hasn't set up their sign-in yet, so there is no password to reset. They can create one at sign-up with this email.")
    if await db.audit_logs.find_one({"action": RESET_ACTION, "target_id": user_id, "ts": {"$gt": time.time() - 60}}):
        raise HTTPException(status_code=429, detail="A reset was just requested for this user. Please wait a minute before trying again.")

    async with httpx.AsyncClient(base_url="https://api.clerk.com/v1", timeout=15,
                                 headers={"Authorization": f"Bearer {os.environ['CLERK_SECRET_KEY']}", "User-Agent": "emergent-app"}) as clerk:
        r = await clerk.post(f"/users/{target['clerk_id']}/password/set_compromised", json={"revoke_all_sessions": True})
    if r.status_code == 404:
        raise HTTPException(status_code=422, detail="This user's sign-in account wasn't found. They can create a new one at sign-up with this email.")
    if r.status_code != 200:
        logger.warning("Clerk set_compromised failed: %s %s", r.status_code, r.text[:200])
        clerk_msg = ((r.json().get("errors") or [{}])[0].get("long_message") if r.headers.get("content-type", "").startswith("application/json") else None)
        raise HTTPException(status_code=502, detail=f"The sign-in service didn't accept the reset{': ' + clerk_msg if clerk_msg else ''}. Nothing was changed; please try again.")

    origin = request.headers.get("origin") or ""
    sign_in_url = f"{origin.rstrip('/')}/sign-in" if origin.startswith("https://") else None
    emailed, note = True, ""
    try:
        await send_email(to=[email], subject=f"Reset your {EMAIL_FROM_NAME} password", html=_reset_email_html(target["name"], sign_in_url),
                         idempotency_key=f"pwreset-{user_id}-{int(time.time() // 60)}")
    except HTTPException as exc:
        emailed, note = False, str(exc.detail)
    await audit(member, RESET_ACTION, "user", user_id, target["name"],
                f"{email} · sessions revoked · {'instructions emailed' if emailed else 'email failed: ' + note}", request)
    if emailed:
        return PasswordResetOut(status="sent", email=email, sessions_revoked=True, emailed=True,
                                message=f"Password reset started. Instructions were sent to {email}, and they've been signed out on all devices.")
    return PasswordResetOut(status="reset_only", email=email, sessions_revoked=True, emailed=False,
                            message=f"Password reset started and they've been signed out, but the instructions email couldn't be sent ({note}). "
                                    f"Ask them to use “Forgot password?” on the sign-in page.")


@router.get("/audit-logs/actions", response_model=List[str])
async def audit_actions(member: dict = Depends(require_perm("users.view"))):
    """Distinct action types recorded for the caller's organization (for the Activity filter)."""
    return sorted(a for a in await db.audit_logs.distinct("action", org_scope(member)) if a)


@router.get("/audit-logs", response_model=AuditPage)
async def audit_logs(
    member: dict = Depends(require_perm("users.view")),
    page: int = Query(1, ge=1, le=100000),
    page_size: int = Query(20, ge=1, le=100),
    user_id: Optional[str] = Query(None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$", description="Events about or performed by this user"),
    action: Optional[str] = Query(None, min_length=1, max_length=120),
    date_from: Optional[date] = Query(None, description="Inclusive, YYYY-MM-DD in `tz`"),
    date_to: Optional[date] = Query(None, description="Inclusive, YYYY-MM-DD in `tz`"),
    tz: Optional[str] = Query(None, max_length=64, description="IANA timezone for the date range (default APP_TZ, else UTC)"),
    q: Optional[str] = Query(None, max_length=100, description="Text in action, user or actor name"),
):
    """Filtered, paginated activity, newest first. Always scoped to the caller's organization."""
    try:
        zone = ZoneInfo(tz or os.environ.get("APP_TZ") or "UTC")
    except Exception:
        raise HTTPException(status_code=422, detail="Unknown timezone.")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="The start date must be on or before the end date.")
    clauses: list[dict] = [org_scope(member)]
    if user_id:
        clauses.append({"$or": [{"target_id": user_id}, {"actor_id": user_id}]})
    if action:
        clauses.append({"action": action})
    ts: dict = {}
    if date_from:
        ts["$gte"] = datetime.combine(date_from, dtime.min, zone).timestamp()
    if date_to:
        ts["$lt"] = datetime.combine(date_to + timedelta(days=1), dtime.min, zone).timestamp()
    if ts:
        clauses.append({"ts": ts})
    if q and q.strip():
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        clauses.append({"$or": [{"action": rx}, {"target_name": rx}, {"actor_name": rx}]})
    filt = {"$and": clauses}
    total = await db.audit_logs.count_documents(filt)
    items = await (db.audit_logs.find(filt, HIDE).sort([("ts", -1), ("id", -1)])
                   .skip((page - 1) * page_size).limit(page_size).to_list(page_size))
    return AuditPage(items=items, total=total, page=page, page_size=page_size, total_pages=-(-total // page_size))
