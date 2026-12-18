"""Phase 7B — Certificate Management (server is the source of truth).

Collections (org-scoped): `cert_templates` (branding + text, soft delete), `cert_rules` (one per org+course),
`certificates` (issued records with history and a template snapshot; `certId` is globally unique for public checks).
Eligibility (course certificates): Phase 7A progress = 100% (or enrollment Completed) plus optional attendance
(present/late ÷ held sessions ≥ minAttendancePercent) and exams (every non-draft exam passed with results published).
Learning-path certificates aren't issued here yet — learning paths are still browser-only.
"""
import random
from datetime import date, datetime, timezone
from typing import Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pymongo.errors import DuplicateKeyError

from lib.auth import LEARNER, audit, current_member, institute_scope, new_id, now_iso, org_scope, require_perm
from lib.course_access import ACCESS_STATES, can_manage, load_course
from lib.dates import today_iso
from lib.db import db
from models.certificates import (CertificateOut, CertImportIn, EligibleOut, IssueIn, RenewIn, RevokeIn, RuleIn, TemplateIn, TemplateOut,
                                 VerifyOut)
from routers.exams import _result as exam_result
from routers.course_rules import attendance_threshold
from routers.progress import _progress
from routers.videos import video_watch_status
from lib.certificate_pdf import certificate_pdf
from lib.notify_email import BRAND, app_url, notify_user

router = APIRouter(prefix="/certificates", tags=["certificates"])
HIDE = {"_id": 0, "org_id": 0, "deleted": 0, "created_at": 0, "created_by": 0}
LIVE = {"deleted": {"$ne": True}}
PLACEHOLDERS_REQUIRED = ("{{learner_name}}", "{{course_name}}")


def _defaults(org_name: str) -> list[dict]:
    return [
        {"id": "tpl-classic", "name": "Classic course completion", "layout": "Classic", "orgName": org_name, "primary": "#312e81", "accent": "#b45309",
         "title": "Certificate of Completion", "body": "This is to certify that {{learner_name}} has successfully completed {{course_name}} on {{issue_date}}.",
         "signatory": "Academic Director", "signatoryTitle": org_name, "isDefault": True},
        {"id": "tpl-modern", "name": "Modern professional", "layout": "Modern", "orgName": org_name, "primary": "#4f46e5", "accent": "#0f766e",
         "title": "Certificate of Achievement", "body": "Awarded to {{learner_name}} for completing {{course_name}}. Issued {{issue_date}} · Certificate ID {{certificate_id}}.",
         "signatory": "Head of Learning", "signatoryTitle": org_name, "isDefault": False},
    ]


async def _org_name(member: dict) -> str:
    org = await db.organizations.find_one({"id": member["org_id"]}, {"_id": 0, "name": 1}) or {}
    return org.get("name") or "Organization"


async def _templates(member: dict) -> list[dict]:
    """Org templates; the two default designs are created once per org, branded with the org's name."""
    org = org_scope(member)
    if (await db.organizations.update_one({"id": member["org_id"], "cert_templates_seeded": {"$ne": True}}, {"$set": {"cert_templates_seeded": True}})).matched_count:
        name, at = await _org_name(member), now_iso()
        for t in _defaults(name):
            await db.cert_templates.update_one({**org, "id": t["id"]}, {"$setOnInsert": {**t, **org, "updatedAt": at, "created_at": at}}, upsert=True)
    return await db.cert_templates.find({**org, **LIVE}, HIDE).sort("created_at", 1).to_list(500)


def _status(c: dict, today: str) -> str:
    if c.get("revoked"):
        return "Revoked"
    return "Expired" if c.get("expiresAt") and c["expiresAt"] < today else "Active"


def _add_months(d: str, months: int) -> str:
    y, m, day = map(int, d.split("-"))
    m0 = m - 1 + months
    y, m = y + m0 // 12, m0 % 12 + 1
    for dd in (day, 30, 29, 28):
        try:
            return date(y, m, dd).isoformat()
        except ValueError:
            continue
    return d


async def _manageable_course_ids(member: dict) -> list[str]:
    courses = await db.courses.find(org_scope(member), {"_id": 0, "id": 1, "trainerIds": 1, "instructor": 1}).to_list(5000)
    return [c["id"] for c in courses if can_manage(c, member)]


async def _scope_filter(member: dict) -> dict:
    """Certificates visible to the caller: learners → own; admins/reports → org (institute for Training Managers);
    trainers → their assigned courses."""
    q = {**org_scope(member), **LIVE}
    if member["role"] == LEARNER:
        return {**q, "userId": member["id"]}
    if "courses.manage" in member["permissions"] or "reports.view" in member["permissions"]:
        if institute_scope(member).get("institute_id"):
            q["userId"] = {"$in": await db.users.distinct("id", institute_scope(member))}
        return q
    return {**q, "targetType": "course", "targetId": {"$in": await _manageable_course_ids(member)}}


async def _get_cert(cert_id: str, member: dict) -> dict:
    doc = await db.certificates.find_one({**(await _scope_filter(member)), "id": cert_id}, HIDE)
    if not doc:
        raise HTTPException(status_code=404, detail="Certificate not found")
    return doc


async def _require_cert_manage(cert: dict, member: dict) -> dict:
    course = await load_course(cert["targetId"], member)
    if not can_manage(course, member):
        raise HTTPException(status_code=403, detail="Only administrators or the course's trainers can change this certificate.")
    return course


async def _rule(member: dict, course_id: str, default_tpl: str) -> dict:
    r = await db.cert_rules.find_one({**org_scope(member), "courseId": course_id}, {"_id": 0, "org_id": 0, "courseId": 0, "updated_at": 0, "updated_by": 0})
    return {**RuleIn(templateId=default_tpl).model_dump(), **(r or {})}


async def _eligibility(member: dict, course: dict, user: dict, rule: dict) -> str | None:
    """Returns the basis text when the learner meets the rule, else None. Uses server data only."""
    org = org_scope(member)
    prog = await _progress(org, user, course, with_lessons=False)
    completed_enrollment = await db.enrollments.find_one({**org, "userId": user["id"], "targetType": "course", "targetId": course["id"], "state": "Completed"}, {"_id": 1})
    if not ((prog["totalLessons"] and prog["percent"] >= 100) or completed_enrollment):
        return None
    basis = [f"Course completed ({prog['completedLessons']}/{prog['totalLessons']} lessons)" if prog["totalLessons"] and prog["percent"] >= 100 else "Enrollment marked Completed"]
    videos = await video_watch_status(org, user["id"], course["id"])  # 95% video rule, server data only
    if videos["eligible"] is False:
        return None
    if videos["eligible"]:
        basis.append(f"videos {videos['percent']}% watched")
    if rule.get("requireAttendance"):
        sessions = await db.live_sessions.find({**org, **LIVE, "courseId": course["id"], "status": {"$in": ["Completed", "Live"]}, "participants.userId": user["id"]},
                                               {"_id": 0, "participants": 1}).to_list(2000)
        present = sum(1 for s in sessions for p in s["participants"] if p["userId"] == user["id"] and p.get("attendance") in ("Present", "Late"))
        if sessions:
            pct = round(present * 100 / len(sessions))
            # The course's attendance rule (Attendance page) wins; else the certificate rule's own minimum (default 75).
            threshold = await attendance_threshold(org, course["id"])
            if pct < (threshold if threshold is not None else rule.get("minAttendancePercent", 75)):
                return None
            basis.append(f"attendance {pct}%")
        else:
            basis.append("no sessions held")
    if rule.get("requireExams"):
        exams = await db.exams.find({**org, **LIVE, "courseId": course["id"], "status": {"$ne": "Draft"}}, {"_id": 0}).to_list(500)
        for e in exams:
            attempts = await db.exam_attempts.find({**org, **LIVE, "examId": e["id"], "userId": user["id"], "status": "Submitted"}, {"_id": 0}).to_list(50)
            if not e.get("resultsPublished") or not any((r := exam_result(e, a))["evaluated"] and r["passed"] for a in attempts):
                return None
        basis.append("exams passed" if exams else "no exams")
    return " · ".join(basis)


# Legacy policy: the server-side 95% video rule for DOWNLOADS applies only to certificates CREATED on the server at/after
# this instant (immutable created_at_ts — never the staff-entered issuedAt). Earlier certificates are exempt.
VIDEO_RULE_CUTOFF_TS = datetime(2026, 12, 17, 12, 40, 0, tzinfo=timezone.utc).timestamp()


def _video_rule_applies(cert: dict) -> bool:
    """True when the 95% download rule applies (no creation time recorded → rule applies, the stricter choice)."""
    ts = cert.get("created_at_ts")
    return cert.get("targetType", "course") == "course" and not (isinstance(ts, (int, float)) and ts < VIDEO_RULE_CUTOFF_TS)


def _history(action: str, member: dict, note: str | None = None) -> dict:
    return {"at": datetime.now(timezone.utc).isoformat(), "action": action, "note": note, "by": member.get("name", "")}


# ---------------------------------------------------------------- templates
@router.get("/templates", response_model=List[TemplateOut])
async def list_templates(member: dict = Depends(current_member)):
    return await _templates(member)


def _check_template(body: TemplateIn):
    if not all(p in body.body for p in PLACEHOLDERS_REQUIRED):
        raise HTTPException(status_code=422, detail="Body text must include {{learner_name}} and {{course_name}}.")
    if body.logo and not body.logo.startswith("data:image/"):
        raise HTTPException(status_code=422, detail="Logo must be an image.")


async def _unique_name(member: dict, name: str, exclude: str | None = None):
    for t in await _templates(member):
        if t["id"] != exclude and t["name"].strip().lower() == name.strip().lower():
            raise HTTPException(status_code=409, detail="A template with this name already exists.")


@router.post("/templates", response_model=TemplateOut, status_code=201)
async def create_template(body: TemplateIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    _check_template(body)
    await _unique_name(member, body.name)
    at = now_iso()
    doc = {**body.model_dump(), "name": body.name.strip(), "id": new_id("tpl"), "isDefault": False, "updatedAt": at, **org_scope(member), "created_at": at, "created_by": member["id"]}
    await db.cert_templates.insert_one(dict(doc))
    await audit(member, "Certificate template created", "organization", member["org_id"], "", doc["name"], request)
    return {k: v for k, v in doc.items() if k not in HIDE}


@router.put("/templates/{template_id}", response_model=TemplateOut)
async def update_template(template_id: str, body: TemplateIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    _check_template(body)
    await _unique_name(member, body.name, template_id)
    res = await db.cert_templates.find_one_and_update({**org_scope(member), **LIVE, "id": template_id},
                                                      {"$set": {**body.model_dump(), "name": body.name.strip(), "updatedAt": now_iso(), "updated_by": member["id"]}},
                                                      projection=HIDE, return_document=True)
    if not res:
        raise HTTPException(status_code=404, detail="Template not found")
    await audit(member, "Certificate template updated", "organization", member["org_id"], "", res["name"], request)
    return res


@router.post("/templates/{template_id}/default", response_model=List[TemplateOut])
async def set_default_template(template_id: str, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    org = org_scope(member)
    if not await db.cert_templates.find_one({**org, **LIVE, "id": template_id}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Template not found")
    await db.cert_templates.update_many(org, {"$set": {"isDefault": False}})
    await db.cert_templates.update_one({**org, "id": template_id}, {"$set": {"isDefault": True}})
    await audit(member, "Default certificate template changed", "organization", member["org_id"], "", template_id, request)
    return await _templates(member)


@router.delete("/templates/{template_id}", status_code=204)
async def delete_template(template_id: str, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    org = org_scope(member)
    templates = await _templates(member)
    t = next((x for x in templates if x["id"] == template_id), None)
    if not t:
        raise HTTPException(status_code=404, detail="Template not found")
    if await db.certificates.find_one({**org, **LIVE, "templateId": template_id}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="This template is used by issued certificates and can't be deleted.")
    if len(templates) == 1:
        raise HTTPException(status_code=409, detail="Keep at least one template.")
    if t.get("isDefault"):
        raise HTTPException(status_code=409, detail="Choose another default template before deleting this one.")
    await db.cert_templates.update_one({**org, "id": template_id}, {"$set": {"deleted": True, "updated_by": member["id"]}})
    await audit(member, "Certificate template deleted", "organization", member["org_id"], "", t["name"], request)


# ---------------------------------------------------------------- rules
@router.get("/rules", response_model=Dict[str, RuleIn])
async def list_rules(member: dict = Depends(current_member)):
    rows = await db.cert_rules.find(org_scope(member), {"_id": 0, "org_id": 0, "updated_at": 0, "updated_by": 0}).to_list(5000)
    return {r.pop("courseId"): r for r in rows}


@router.put("/rules/{course_id}", response_model=RuleIn)
async def save_rule(course_id: str, body: RuleIn, request: Request, member: dict = Depends(current_member)):
    course = await load_course(course_id, member)
    if not can_manage(course, member):
        raise HTTPException(status_code=403, detail="Only administrators or the course's trainers can change its certificate rules.")
    if body.templateId and not await db.cert_templates.find_one({**org_scope(member), **LIVE, "id": body.templateId}, {"_id": 1}):
        raise HTTPException(status_code=422, detail="Select an existing certificate template.")
    await db.cert_rules.update_one({**org_scope(member), "courseId": course_id}, {"$set": {**body.model_dump(), "updated_at": now_iso(), "updated_by": member["id"]}}, upsert=True)
    await audit(member, "Certificate rule updated", "course", course_id, course.get("name", ""), "", request)
    return body


# ---------------------------------------------------------------- eligibility + issuance
@router.get("/eligible", response_model=List[EligibleOut])
async def eligible_learners(member: dict = Depends(current_member)):
    """Learners who meet their course's rule (Phase 7A progress, attendance, exams) — for course staff."""
    if member["role"] == LEARNER:
        return []
    org = org_scope(member)
    default_tpl = next((t["id"] for t in await _templates(member) if t.get("isDefault")), "")
    allowed_users = set(await db.users.distinct("id", institute_scope(member)))
    out = []
    for cid in await _manageable_course_ids(member):
        course = await db.courses.find_one({**org, "id": cid}, {"_id": 0, "id": 1, "name": 1})
        rule = await _rule(member, cid, default_tpl)
        if not rule["enabled"]:
            continue
        uids = await db.enrollments.distinct("userId", {**org, "targetType": "course", "targetId": cid, "state": {"$in": ACCESS_STATES}})
        for u in await db.users.find({**org, "id": {"$in": [x for x in uids if x in allowed_users]}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(uids) or 1):
            basis = await _eligibility(member, course, u, rule)
            if basis:
                out.append({"key": f"course-{cid}-{u['id']}", "userId": u["id"], "name": u["name"], "targetId": cid, "targetName": course["name"], "basis": basis})
    return out


@router.get("", response_model=List[CertificateOut])
async def list_certificates(member: dict = Depends(current_member)):
    certs = await db.certificates.find(await _scope_filter(member), HIDE).sort("created_at_ts", -1).to_list(20000)
    if member["role"] == LEARNER:  # own certificates only (scope filter); download lock comes from the server video rule
        org, cache = org_scope(member), {}
        for c in certs:
            if _video_rule_applies(c):
                if c["targetId"] not in cache:
                    cache[c["targetId"]] = await video_watch_status(org, member["id"], c["targetId"])
                c["videoEligibility"] = cache[c["targetId"]]
            elif c.get("targetType", "course") == "course":
                c["videoEligibility"] = None  # legacy (created before the cutoff): exempt — no download lock
    return certs


async def _new_cert_id() -> str:
    year = datetime.now(timezone.utc).year
    for _ in range(20):
        cid = f"CW-{year}-{random.randint(10000, 99999)}"
        if not await db.certificates.find_one({"certId": cid}, {"_id": 1}):
            return cid
    return f"CW-{year}-{random.randint(100000, 999999)}"


@router.post("", response_model=CertificateOut, status_code=201)
async def issue_certificate(body: IssueIn, request: Request, member: dict = Depends(current_member)):
    course = await load_course(body.courseId, member)
    if not can_manage(course, member):
        raise HTTPException(status_code=403, detail="Only administrators or the course's trainers can issue its certificates.")
    org = org_scope(member)
    user = await db.users.find_one({**institute_scope(member), "id": body.userId}, {"_id": 0, "id": 1, "name": 1})
    if not user:
        raise HTTPException(status_code=404, detail="Learner not found")
    templates = await _templates(member)
    tpl = next((t for t in templates if t["id"] == body.templateId), None)
    if not tpl:
        raise HTTPException(status_code=422, detail="Select a certificate template.")
    rule = await _rule(member, course["id"], next((t["id"] for t in templates if t.get("isDefault")), ""))
    if not rule["enabled"]:
        raise HTTPException(status_code=409, detail="Certificates are turned off for this course.")
    if not await _eligibility(member, course, user, rule):
        raise HTTPException(status_code=409, detail="This learner hasn't met the completion requirements.")
    if body.expiresAt and body.expiresAt <= body.issuedAt:
        raise HTTPException(status_code=422, detail="Expiry date must be after the issue date.")
    expires = body.expiresAt or (_add_months(body.issuedAt, rule["validityMonths"]) if rule["validityMonths"] else "")
    holds = await db.certificates.find_one({**org, **LIVE, "userId": user["id"], "targetType": "course", "targetId": course["id"], "revoked": False}, {"_id": 1})
    if holds and not (body.allowDuplicate and rule["allowReissue"]):
        raise HTTPException(status_code=409, detail="This learner already holds an active certificate for this course."
                            + ("" if rule["allowReissue"] else " Re-issue isn't allowed by this course's rule."))
    at = now_iso()
    doc = {"id": new_id("crt"), "userId": user["id"], "learnerName": user["name"], "targetType": "course", "targetId": course["id"], "targetName": course["name"],
           "templateId": tpl["id"], "template": tpl, "issuedAt": body.issuedAt, "expiresAt": expires, "revoked": False,
           "history": [_history("Issued (duplicate permitted)" if holds else "Issued", member, f"Template: {tpl['name']}")],
           **org, "created_at": at, "created_at_ts": datetime.now(timezone.utc).timestamp(), "created_by": member["id"]}
    for _ in range(5):
        doc["certId"] = await _new_cert_id()
        try:
            await db.certificates.insert_one(dict(doc))
            break
        except DuplicateKeyError:
            continue
    await audit(member, "Certificate issued", "course", course["id"], course["name"], f"{doc['certId']} → {user['name']}", request)
    await notify_user(org, user["id"], key=f"certificate-{doc['id']}", subject=f"Your certificate for {course['name']}"[:150],
                      heading="You've earned a certificate", intro="Congratulations — a certificate has been issued to you.",
                      details=[("Course", course["name"]), ("Certificate ID", doc["certId"]), ("Issued", body.issuedAt)],
                      cta_label="View my certificates", url=app_url(request, "/dashboard/learner/certificates"))
    return {k: v for k, v in doc.items() if k not in HIDE and k != "created_at_ts"}


async def _push(cert: dict, member: dict, update: dict, entry: dict) -> dict:
    return await db.certificates.find_one_and_update({**org_scope(member), "id": cert["id"]}, {"$set": update, "$push": {"history": entry}},
                                                     projection=HIDE, return_document=True)


@router.get("/{cert_id}/download")
async def download_certificate(cert_id: str, member: dict = Depends(current_member)):
    """Certificate PDF rendered on the server from the stored record + its template snapshot (nothing from the browser).
    Visibility = the same scope as GET /certificates (learners: own only; org/institute; trainers: their courses).
    Learners: revoked certificates and courses failing the server 95% video rule are refused."""
    cert = await _get_cert(cert_id, member)
    if member["role"] == LEARNER:
        if cert.get("revoked"):
            raise HTTPException(status_code=409, detail="This certificate has been revoked.")
        if _video_rule_applies(cert):  # legacy certificates created before the cutoff are exempt
            videos = await video_watch_status(org_scope(member), member["id"], cert["targetId"])
            if videos["eligible"] is False:
                raise HTTPException(status_code=403, detail=f"Watch at least 95% of the course videos to download this certificate ({videos['percent']}% so far).")
    template = cert.get("template") or next((t for t in await _templates(member) if t["id"] == cert.get("templateId")), None) \
        or next((t for t in await _templates(member) if t.get("isDefault")), None)
    if not template:
        raise HTTPException(status_code=409, detail="This certificate's template is no longer available.")
    pdf = certificate_pdf(template, cert)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{cert["certId"]}.pdf"', "Cache-Control": "no-store"})


@router.post("/{cert_id}/revoke", response_model=CertificateOut)
async def revoke_certificate(cert_id: str, body: RevokeIn, request: Request, member: dict = Depends(current_member)):
    cert = await _get_cert(cert_id, member)
    course = await _require_cert_manage(cert, member)
    if cert.get("revoked"):
        raise HTTPException(status_code=409, detail="This certificate is already revoked.")
    res = await _push(cert, member, {"revoked": True, "revokeReason": body.reason.strip()}, _history("Revoked", member, body.reason.strip()))
    await audit(member, "Certificate revoked", "course", course["id"], course.get("name", ""), cert["certId"], request)
    return res


@router.post("/{cert_id}/renew", response_model=CertificateOut)
async def renew_certificate(cert_id: str, body: RenewIn, request: Request, member: dict = Depends(current_member)):
    cert = await _get_cert(cert_id, member)
    course = await _require_cert_manage(cert, member)
    if cert.get("revoked"):
        raise HTTPException(status_code=409, detail="A revoked certificate can't be renewed.")
    if body.expiresAt <= today_iso():
        raise HTTPException(status_code=422, detail="New expiry date must be in the future.")
    res = await _push(cert, member, {"expiresAt": body.expiresAt}, _history("Renewed", member, f"Valid until {body.expiresAt}"))
    await audit(member, "Certificate renewed", "course", course["id"], course.get("name", ""), cert["certId"], request)
    return res


@router.post("/{cert_id}/remind", response_model=CertificateOut)
async def record_reminder(cert_id: str, member: dict = Depends(current_member)):
    cert = await _get_cert(cert_id, member)
    await _require_cert_manage(cert, member)
    return await _push(cert, member, {}, _history("Renewal reminder", member, "Reminder recorded in the LMS — no email was sent"))


# ---------------------------------------------------------------- public verification (no sign-in)
@router.get("/verify/{cert_code}", response_model=VerifyOut)
async def verify_certificate(cert_code: str):
    code = cert_code.strip().upper()
    if not code or len(code) > 40:
        raise HTTPException(status_code=404, detail="No certificate matches this ID.")
    c = await db.certificates.find_one({"certId": code, **LIVE}, {"_id": 0})
    if not c:
        raise HTTPException(status_code=404, detail="No certificate matches this ID.")
    org = await db.organizations.find_one({"id": c["org_id"]}, {"_id": 0, "name": 1}) or {}
    return {"certId": c["certId"], "learnerName": c["learnerName"], "targetName": c["targetName"], "issuedAt": c["issuedAt"], "expiresAt": c.get("expiresAt", ""),
            "status": _status(c, today_iso()), "revokeReason": c.get("revokeReason"), "orgName": org.get("name", ""), "template": c.get("template")}


# ---------------------------------------------------------------- one-time browser import
@router.post("/import", response_model=List[CertificateOut])
async def import_certificates(body: CertImportIn, request: Request, member: dict = Depends(require_perm("courses.manage"))):
    """Moves this browser's templates, rules and issued certificates once per organization (ids and certIds kept;
    never overwrites server records; certificates only for existing org users and courses)."""
    org = org_scope(member)
    res = await db.organizations.update_one({"id": member["org_id"], "certificates_imported": {"$ne": True}}, {"$set": {"certificates_imported": True}})
    if res.matched_count:
        at = now_iso()
        await _templates(member)  # seed defaults first so ids line up
        for t in body.templates:
            await db.cert_templates.update_one({**org, "id": t.id}, {"$setOnInsert": {**t.model_dump(), "isDefault": False, **org, "created_at": at}}, upsert=True)
        if any(t.isDefault for t in body.templates):
            default = next(t.id for t in body.templates if t.isDefault)
            await db.cert_templates.update_many(org, {"$set": {"isDefault": False}})
            await db.cert_templates.update_one({**org, "id": default}, {"$set": {"isDefault": True}})
        courses = {c["id"]: c for c in await db.courses.find(org, {"_id": 0, "id": 1, "name": 1}).to_list(5000)}
        for cid, r in body.rules.items():
            if cid in courses:
                await db.cert_rules.update_one({**org, "courseId": cid}, {"$setOnInsert": {**r.model_dump(), "updated_at": at}}, upsert=True)
        users = set(await db.users.distinct("id", org))
        tpls = {t["id"]: t for t in await db.cert_templates.find({**org, **LIVE}, HIDE).to_list(500)}
        n, ts = 0, datetime.now(timezone.utc).timestamp()
        for i, c in enumerate(body.certificates):
            if c.targetType != "course" or c.targetId not in courses or c.userId not in users:
                continue
            d = c.model_dump()
            d.update({"certId": c.certId.strip().upper(), "template": tpls.get(c.templateId), **org, "created_at": at, "created_at_ts": ts - i, "created_by": member["id"]})
            try:
                r = await db.certificates.update_one({**org, "id": c.id}, {"$setOnInsert": d}, upsert=True)
                n += 1 if r.upserted_id else 0
            except DuplicateKeyError:  # certId already used elsewhere — skip rather than overwrite
                continue
        await audit(member, "Certificates imported", "organization", member["org_id"], "", f"{n} certificates", request)
    return await list_certificates(member)
