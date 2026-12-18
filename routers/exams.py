"""Examinations, question bank and attempts (models mirror components/exams/examData.ts + questionBank.ts).
Collections: exams, exam_attempts, question_bank, question_categories — all org-scoped, soft-deleted.
Timing uses the UTC instants the client sends with each exam (startAtUtc/endAtUtc) and the server's clock."""
import random
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from lib.auth import LEARNER, audit, current_member, new_id, now_iso, org_scope, require_perm
from lib.course_access import ACCESS_STATES, can_manage, load_course
from lib.notify_email import BRAND, app_url, notify_user
from lib.db import db

router = APIRouter(tags=["examinations"])
HIDE = {"_id": 0, "org_id": 0, "deleted": 0, "created_at": 0, "created_by": 0, "updated_at": 0, "updated_by": 0}
LIVE = {"deleted": {"$ne": True}}
OBJECTIVE = {"mcq", "multi", "truefalse"}
GRACE = timedelta(seconds=120)  # network/clock slack after the deadline
QType = Literal["mcq", "multi", "truefalse", "short", "descriptive"]


class QOption(BaseModel):
    id: str
    text: str


class Question(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=64)
    type: QType
    text: str = Field(min_length=1)
    options: List[QOption] = []
    correct: List[str] = []
    marks: float = Field(gt=0, le=1000)
    weightage: float = Field(default=1, gt=0, le=10)
    modelAnswer: str = ""
    sourceBankId: Optional[str] = None


class ExamIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    courseId: str = Field(min_length=1)
    duration: int = Field(ge=1, le=600)
    maxMarks: float = Field(gt=0)
    passMarks: float = Field(ge=0)
    maxAttempts: int = Field(ge=1, le=50)
    status: Literal["Draft", "Scheduled", "Active", "Completed", "Published"] = "Draft"
    instructions: str = ""
    startAt: str
    endAt: str
    startAtUtc: str
    endAtUtc: str
    randomizeQuestions: bool = False
    randomizeOptions: bool = False
    resultsPublished: bool = False
    publishedAt: Optional[str] = None
    questions: List[Question] = []


class Attempt(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    examId: str
    userId: str
    attemptNo: int
    status: Literal["In progress", "Submitted"] = "Submitted"
    startedAt: str
    deadline: Optional[str] = None
    submittedAt: str = ""
    timeExpired: bool = False
    questionOrder: List[str] = []
    optionOrder: Dict[str, List[str]] = {}
    answers: Dict[str, List[str]] = {}
    flagged: List[str] = []
    autoScores: Optional[Dict[str, float]] = None
    manualScores: Dict[str, float] = {}
    feedback: Dict[str, str] = {}
    overallFeedback: str = ""
    evaluatedAt: Optional[str] = None
    result: Optional[dict] = None
    resultWithheld: bool = False


class SubmitIn(BaseModel):
    answers: Dict[str, List[str]] = {}
    flagged: List[str] = []
    questionOrder: List[str] = []
    optionOrder: Dict[str, List[str]] = {}
    timeExpired: bool = False


class StartIn(BaseModel):
    userId: Optional[str] = None  # admin "take as learner" preview; learners always start their own


class EvalIn(BaseModel):
    manualScores: Dict[str, float] = {}
    feedback: Dict[str, str] = {}
    overallFeedback: str = ""


class BankQuestion(Question):
    categoryId: str = ""
    subject: str = ""
    topic: str = ""
    difficulty: Literal["Easy", "Medium", "Hard"] = "Medium"
    status: Literal["Active", "Draft", "Archived"] = "Active"
    updatedAt: str = ""


class Category(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    description: str = ""


class BankOut(BaseModel):
    questions: List[BankQuestion]
    categories: List[Category]


class ExamImport(BaseModel):
    exams: List[ExamIn] = []
    attempts: List[Attempt] = []


# ---------------------------------------------------------------- helpers

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dt(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _eff(q: dict) -> float:
    return round(q["marks"] * q.get("weightage", 1), 2)


def _auto(q: dict, answer: list) -> float:
    if q["type"] not in OBJECTIVE:
        return 0
    given = "|".join(sorted(answer or []))
    return _eff(q) if given and given == "|".join(sorted(q.get("correct", []))) else 0


def _result(exam: dict, a: dict) -> dict:
    obtained, pending = 0.0, 0
    auto = a.get("autoScores") or {}
    for q in exam["questions"]:
        if q["type"] in OBJECTIVE:
            obtained += auto.get(q["id"], 0)
        elif q["id"] in a.get("manualScores", {}):
            obtained += a["manualScores"][q["id"]]
        elif any(v.strip() for v in a.get("answers", {}).get(q["id"], [])):
            pending += 1
    obtained = round(obtained, 2)
    return {"obtained": obtained, "max": exam["maxMarks"], "percent": round(obtained * 100 / exam["maxMarks"]) if exam["maxMarks"] else 0,
            "pending": pending, "evaluated": pending == 0, "passed": obtained >= exam["passMarks"]}


async def _course_staff(course_id: str, member: dict) -> dict:
    """Exam authoring/evaluation: exams.manage plus admin course rights or assignment as the course's trainer."""
    course = await load_course(course_id, member)
    if "exams.manage" not in member["permissions"] or not can_manage(course, member):
        raise HTTPException(status_code=403, detail="Only administrators or the course's assigned trainers can manage this examination.")
    return course


async def _exam(exam_id: str, member: dict) -> dict:
    e = await db.exams.find_one({**org_scope(member), **LIVE, "id": exam_id}, HIDE)
    if not e:
        raise HTTPException(status_code=404, detail="Examination not found")
    return e


async def _enrolled_courses(member: dict, user_id: str) -> list:
    return await db.enrollments.distinct("targetId", {**org_scope(member), "userId": user_id, "targetType": "course", "state": {"$in": ACCESS_STATES}})


def _learner_exam(e: dict) -> dict:
    if e.get("resultsPublished"):
        return e
    return {**e, "questions": [{**q, "correct": [], "modelAnswer": ""} for q in e["questions"]]}


def _learner_attempt(a: dict, exam: dict | None) -> dict:
    if exam and exam.get("resultsPublished"):
        return a
    return {**a, "autoScores": {}, "manualScores": {}, "feedback": {}, "overallFeedback": "", "result": None, "resultWithheld": True}


async def _validate_exam(body: ExamIn, member: dict):
    if _dt(body.endAtUtc) <= _dt(body.startAtUtc):
        raise HTTPException(status_code=422, detail="The end date must be after the start date.")
    if body.passMarks > body.maxMarks:
        raise HTTPException(status_code=422, detail="Passing marks can't exceed total marks.")
    ids = [q.id for q in body.questions]
    if len(ids) != len(set(ids)):
        raise HTTPException(status_code=422, detail="Question ids must be unique within an examination.")
    for q in body.questions:
        if q.type in OBJECTIVE and not q.correct:
            raise HTTPException(status_code=422, detail=f"Set the correct answer for “{q.text[:40]}”.")
        if q.type in ("mcq", "multi") and not set(q.correct) <= {o.id for o in q.options}:
            raise HTTPException(status_code=422, detail=f"The correct answer of “{q.text[:40]}” isn't one of its options.")
    refs = [q.sourceBankId for q in body.questions if q.sourceBankId]
    if refs:
        found = set(await db.question_bank.distinct("id", {**org_scope(member), **LIVE, "id": {"$in": refs}}))
        if missing := [r for r in refs if r not in found]:
            raise HTTPException(status_code=422, detail=f"{len(missing)} question(s) reference a Question Bank item that doesn't exist in your organization.")
    if body.status != "Draft" and not body.questions:
        raise HTTPException(status_code=422, detail="Add at least one question before scheduling the examination.")


async def _close_expired(member: dict, exam: dict, user_id: str):
    """An in-progress attempt past its deadline is closed as time-expired (objective answers evaluated)."""
    for a in await db.exam_attempts.find({**org_scope(member), **LIVE, "examId": exam["id"], "userId": user_id, "status": "In progress"}, HIDE).to_list(10):
        if a.get("deadline") and _now() > _dt(a["deadline"]) + GRACE:
            auto = {q["id"]: _auto(q, a["answers"].get(q["id"], [])) for q in exam["questions"]}
            await db.exam_attempts.update_one({"id": a["id"], **org_scope(member)}, {"$set": {"status": "Submitted", "submittedAt": a["deadline"], "timeExpired": True, "autoScores": auto}})


def _attempt_out(a: dict, exam: dict) -> dict:
    return {**a, "result": _result(exam, a) if a.get("status") == "Submitted" else None}


# ---------------------------------------------------------------- examinations

@router.get("/exams", response_model=List[ExamIn])
async def list_exams(member: dict = Depends(current_member)):
    q = {**org_scope(member), **LIVE}
    if member["role"] == LEARNER:
        rows = await db.exams.find({**q, "status": {"$ne": "Draft"}, "courseId": {"$in": await _enrolled_courses(member, member["id"])}}, HIDE).to_list(2000)
        return [_learner_exam(e) for e in rows]
    if "exams.manage" not in member["permissions"] and "reports.view" not in member["permissions"]:
        raise HTTPException(status_code=403, detail="You don't have permission for this action.")
    if "courses.manage" not in member["permissions"]:  # trainers: assigned courses only
        q["courseId"] = {"$in": await db.courses.distinct("id", {**org_scope(member), "$or": [{"trainerIds": member["id"]}, {"instructor": member["name"]}]})}
    return await db.exams.find(q, HIDE).sort("startAtUtc", -1).to_list(2000)


@router.post("/exams", response_model=ExamIn, status_code=201)
async def create_exam(body: ExamIn, request: Request, member: dict = Depends(current_member)):
    course = await _course_staff(body.courseId, member)
    await _validate_exam(body, member)
    if await db.exams.find_one({**org_scope(member), "id": body.id}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="An examination with this id already exists.")
    doc = {**body.model_dump(), **org_scope(member), "created_at": now_iso(), "created_by": member["id"]}
    await db.exams.insert_one(doc)
    await audit(member, "Examination created", "course", body.courseId, course["name"], body.title, request)
    return body


@router.put("/exams/{exam_id}", response_model=ExamIn)
async def update_exam(exam_id: str, body: ExamIn, request: Request, member: dict = Depends(current_member)):
    old = await _exam(exam_id, member)
    course = await _course_staff(old["courseId"], member)
    if body.courseId != old["courseId"]:
        await _course_staff(body.courseId, member)
    await _validate_exam(body, member)
    if body.id != exam_id:
        raise HTTPException(status_code=400, detail="Examination id can't change.")
    data = body.model_dump()
    if data["status"] == "Draft" and old["status"] != "Draft" and await db.exam_attempts.find_one({**org_scope(member), **LIVE, "examId": exam_id}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="Learners have already attempted this examination — it can't return to draft.")
    if data["status"] == "Published" and not old.get("resultsPublished"):
        await _check_all_evaluated(old, member)
        data.update({"resultsPublished": True, "publishedAt": old.get("publishedAt") or now_iso()})
    await db.exams.update_one({**org_scope(member), "id": exam_id}, {"$set": {**data, "updated_at": now_iso(), "updated_by": member["id"]}})
    await audit(member, "Examination updated", "course", body.courseId, course["name"], f"{body.title} · {body.status}", request)
    return data


@router.delete("/exams/{exam_id}", status_code=204)
async def delete_exam(exam_id: str, request: Request, member: dict = Depends(current_member)):
    old = await _exam(exam_id, member)
    course = await _course_staff(old["courseId"], member)
    at = now_iso()  # soft delete keeps the attempt history recoverable
    await db.exams.update_one({**org_scope(member), "id": exam_id}, {"$set": {"deleted": True, "deleted_at": at, "deleted_by": member["id"]}})
    await db.exam_attempts.update_many({**org_scope(member), "examId": exam_id}, {"$set": {"deleted": True, "deleted_at": at}})
    await audit(member, "Examination deleted", "course", old["courseId"], course["name"], old["title"], request)


async def _set_status(exam_id: str, member: dict, request: Request, change: dict, label: str) -> dict:
    old = await _exam(exam_id, member)
    course = await _course_staff(old["courseId"], member)
    await db.exams.update_one({**org_scope(member), "id": exam_id}, {"$set": {**change, "updated_at": now_iso(), "updated_by": member["id"]}})
    await audit(member, label, "course", old["courseId"], course["name"], old["title"], request)
    return {**old, **change}


async def _check_all_evaluated(exam: dict, member: dict):
    rows = await db.exam_attempts.find({**org_scope(member), **LIVE, "examId": exam["id"], "status": "Submitted"}, HIDE).to_list(10000)
    pending = sum(1 for a in rows if not _result(exam, a)["evaluated"])
    if pending:
        raise HTTPException(status_code=409, detail=f"Evaluate {pending} pending attempt(s) before publishing results.")


@router.post("/exams/{exam_id}/publish", response_model=ExamIn)
async def publish_exam(exam_id: str, request: Request, member: dict = Depends(current_member)):
    e = await _exam(exam_id, member)
    if not e["questions"]:
        raise HTTPException(status_code=422, detail="Add at least one question before publishing.")
    return await _set_status(exam_id, member, request, {"status": "Scheduled"}, "Examination published")


@router.post("/exams/{exam_id}/unpublish", response_model=ExamIn)
async def unpublish_exam(exam_id: str, request: Request, member: dict = Depends(current_member)):
    if await db.exam_attempts.find_one({**org_scope(member), **LIVE, "examId": exam_id}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="Learners have already attempted this examination — it can't return to draft.")
    return await _set_status(exam_id, member, request, {"status": "Draft"}, "Examination unpublished")


@router.post("/exams/{exam_id}/results/publish", response_model=ExamIn)
async def publish_results(exam_id: str, request: Request, member: dict = Depends(current_member)):
    exam = await _exam(exam_id, member)
    await _check_all_evaluated(exam, member)
    out = await _set_status(exam_id, member, request, {"resultsPublished": True, "status": "Published", "publishedAt": now_iso()}, "Exam results published")
    if not exam.get("resultsPublished"):  # emails only on the change to published; each learner gets only their own notice
        course = await db.courses.find_one({**org_scope(member), "id": exam["courseId"]}, {"_id": 0, "name": 1}) or {}
        for uid in await db.exam_attempts.distinct("userId", {**org_scope(member), **LIVE, "examId": exam_id, "status": "Submitted"}):
            await notify_user(org_scope(member), uid, key=f"exam-results-{exam_id}-{uid}",
                              subject=f"Results published: {exam['title']}"[:150], heading="Your exam result is available",
                              intro="Results have been published for an exam you took.",
                              details=[("Exam", exam["title"]), ("Course", course.get("name", ""))],
                              cta_label="View my result", url=app_url(request, "/dashboard/learner/exams"))
    return out


@router.post("/exams/{exam_id}/results/withhold", response_model=ExamIn)
async def withhold_results(exam_id: str, request: Request, member: dict = Depends(current_member)):
    return await _set_status(exam_id, member, request, {"resultsPublished": False, "status": "Completed"}, "Exam results withheld")


# ---------------------------------------------------------------- attempts

@router.get("/exam-attempts", response_model=List[Attempt])
async def list_attempts(member: dict = Depends(current_member)):
    q = {**org_scope(member), **LIVE}
    if member["role"] == LEARNER:
        q["userId"] = member["id"]
    exams = {e["id"]: e for e in await list_exams(member)} if member["role"] != LEARNER else \
        {e["id"]: e for e in await db.exams.find({**org_scope(member), **LIVE}, HIDE).to_list(2000)}
    q["examId"] = {"$in": list(exams)}
    rows = await db.exam_attempts.find(q, HIDE).sort("startedAt", -1).to_list(20000)
    out = [_attempt_out(a, exams[a["examId"]]) for a in rows]
    return [_learner_attempt(a, exams[a["examId"]]) for a in out] if member["role"] == LEARNER else out


@router.post("/exams/{exam_id}/attempts", response_model=Attempt)
async def start_attempt(exam_id: str, body: StartIn, request: Request, member: dict = Depends(current_member)):
    exam = await _exam(exam_id, member)
    user_id = member["id"]
    if body.userId and body.userId != member["id"]:
        await _course_staff(exam["courseId"], member)  # staff "take as learner" preview, audited
        user_id = body.userId
    learner = await db.users.find_one({**org_scope(member), "id": user_id}, {"_id": 0, "role": 1, "status": 1})
    if not learner or learner.get("role") != LEARNER or learner.get("status") != "Active":
        raise HTTPException(status_code=403, detail="Only active learners can attempt examinations.")
    if exam["courseId"] not in await _enrolled_courses(member, user_id):
        raise HTTPException(status_code=403, detail="Enroll in this examination's course first.")
    if exam["status"] not in ("Scheduled", "Active"):
        raise HTTPException(status_code=409, detail="This examination isn't open for attempts.")
    now = _now()
    if now < _dt(exam["startAtUtc"]):
        raise HTTPException(status_code=409, detail=f"This examination opens at {exam['startAt'].replace('T', ' ')}.")
    if now > _dt(exam["endAtUtc"]):
        raise HTTPException(status_code=409, detail="The examination window has ended.")
    if not exam["questions"]:
        raise HTTPException(status_code=409, detail="This examination has no questions yet.")
    await _close_expired(member, exam, user_id)
    active = await db.exam_attempts.find_one({**org_scope(member), **LIVE, "examId": exam_id, "userId": user_id, "status": "In progress"}, HIDE)
    if active:  # one active attempt at a time — resume it instead of creating another
        return _learner_attempt(active, exam) if member["role"] == LEARNER else active
    used = await db.exam_attempts.count_documents({**org_scope(member), **LIVE, "examId": exam_id, "userId": user_id})
    if used >= exam["maxAttempts"]:
        raise HTTPException(status_code=409, detail="No attempts left for this examination.")
    order = [q["id"] for q in exam["questions"]]
    if exam.get("randomizeQuestions"):
        random.shuffle(order)
    opt = {q["id"]: (random.sample([o["id"] for o in q["options"]], len(q["options"])) if exam.get("randomizeOptions") else [o["id"] for o in q["options"]])
           for q in exam["questions"] if q["options"]}
    deadline = min(now + timedelta(minutes=exam["duration"]), _dt(exam["endAtUtc"]))
    doc = {"id": new_id("ATT"), "examId": exam_id, "userId": user_id, "attemptNo": used + 1, "status": "In progress", "startedAt": now.isoformat(),
           "deadline": deadline.isoformat(), "submittedAt": "", "timeExpired": False, "questionOrder": order, "optionOrder": opt, "answers": {}, "flagged": [],
           "autoScores": None, "manualScores": {}, "feedback": {}, "overallFeedback": "", **org_scope(member), "created_by": member["id"], "created_at": now_iso()}
    await db.exam_attempts.insert_one(dict(doc))
    if user_id != member["id"]:
        await audit(member, "Exam attempt started for learner", "exam", exam_id, exam["title"], user_id, request)
    return {k: v for k, v in doc.items() if k not in HIDE}


async def _own_attempt(attempt_id: str, member: dict) -> tuple[dict, dict]:
    a = await db.exam_attempts.find_one({**org_scope(member), **LIVE, "id": attempt_id}, HIDE)
    if not a:
        raise HTTPException(status_code=404, detail="Attempt not found")
    exam = await _exam(a["examId"], member)
    if a["userId"] != member["id"]:
        await _course_staff(exam["courseId"], member)
    return a, exam


@router.put("/exam-attempts/{attempt_id}/answers", response_model=Attempt)
async def save_answers(attempt_id: str, body: SubmitIn, member: dict = Depends(current_member)):
    a, exam = await _own_attempt(attempt_id, member)
    if a["status"] != "In progress":
        raise HTTPException(status_code=409, detail="This attempt has already been submitted.")
    if _now() > _dt(a["deadline"]) + GRACE:
        raise HTTPException(status_code=409, detail="The time allowed for this attempt has passed.")
    await db.exam_attempts.update_one({"id": attempt_id, **org_scope(member)}, {"$set": {"answers": body.answers, "flagged": body.flagged}})
    return _learner_attempt({**a, "answers": body.answers, "flagged": body.flagged}, exam)


@router.post("/exam-attempts/{attempt_id}/submit", response_model=Attempt)
async def submit_attempt(attempt_id: str, body: SubmitIn, member: dict = Depends(current_member)):
    a, exam = await _own_attempt(attempt_id, member)
    if a["status"] != "In progress":
        raise HTTPException(status_code=409, detail="This attempt has already been submitted.")
    now, deadline = _now(), _dt(a["deadline"])
    late = now > deadline + GRACE
    # Answers arriving after the deadline (plus grace) are rejected; the last saved answers are kept.
    answers = a["answers"] if late else {k: v for k, v in body.answers.items() if k in {q["id"] for q in exam["questions"]}}
    auto = {q["id"]: _auto(q, answers.get(q["id"], [])) for q in exam["questions"]}
    upd = {"status": "Submitted", "submittedAt": (deadline if late else now).isoformat(), "timeExpired": late or body.timeExpired or now > deadline,
           "answers": answers, "flagged": body.flagged, "autoScores": auto, "questionOrder": body.questionOrder or a["questionOrder"], "optionOrder": body.optionOrder or a["optionOrder"]}
    if not any(q["type"] not in OBJECTIVE for q in exam["questions"]):
        upd["evaluatedAt"] = now_iso()  # fully objective — evaluated automatically
    res = await db.exam_attempts.update_one({"id": attempt_id, **org_scope(member), "status": "In progress"}, {"$set": upd})
    if not res.modified_count:
        raise HTTPException(status_code=409, detail="This attempt has already been submitted.")
    out = _attempt_out({**a, **upd}, exam)
    return _learner_attempt(out, exam) if member["role"] == LEARNER else out


@router.put("/exam-attempts/{attempt_id}/evaluation", response_model=Attempt)
async def evaluate(attempt_id: str, body: EvalIn, request: Request, member: dict = Depends(current_member)):
    a = await db.exam_attempts.find_one({**org_scope(member), **LIVE, "id": attempt_id}, HIDE)
    if not a:
        raise HTTPException(status_code=404, detail="Attempt not found")
    exam = await _exam(a["examId"], member)
    await _course_staff(exam["courseId"], member)
    if a["status"] != "Submitted":
        raise HTTPException(status_code=409, detail="Only submitted attempts can be evaluated.")
    subjective = {q["id"]: _eff(q) for q in exam["questions"] if q["type"] not in OBJECTIVE}
    for qid, v in body.manualScores.items():
        if qid not in subjective or v < 0 or v > subjective[qid]:
            raise HTTPException(status_code=422, detail=f"Marks must be between 0 and {subjective.get(qid, 0)} for each answer.")
    upd = {"manualScores": body.manualScores, "feedback": body.feedback, "overallFeedback": body.overallFeedback.strip(), "evaluatedAt": now_iso(), "evaluatedBy": member["id"]}
    await db.exam_attempts.update_one({"id": attempt_id, **org_scope(member)}, {"$set": upd})
    await audit(member, "Exam attempt evaluated", "exam", exam["id"], exam["title"], attempt_id, request)
    return _attempt_out({**a, **upd}, exam)


# ---------------------------------------------------------------- question bank

@router.get("/question-bank", response_model=BankOut)
async def get_bank(member: dict = Depends(require_perm("exams.manage"))):
    return {"questions": await db.question_bank.find({**org_scope(member), **LIVE}, HIDE).to_list(20000),
            "categories": await db.question_categories.find({**org_scope(member), **LIVE}, HIDE).to_list(2000)}


@router.put("/question-bank/questions/{qid}", response_model=BankQuestion)
async def upsert_question(qid: str, body: BankQuestion, member: dict = Depends(require_perm("exams.manage"))):
    if body.id != qid:
        raise HTTPException(status_code=400, detail="Question id must match the URL.")
    if body.categoryId and not await db.question_categories.find_one({**org_scope(member), **LIVE, "id": body.categoryId}, {"_id": 1}):
        raise HTTPException(status_code=422, detail="Pick a question category from your organization.")
    if body.type in OBJECTIVE and not body.correct:
        raise HTTPException(status_code=422, detail="Set the correct answer.")
    data = {**body.model_dump(), "updatedAt": now_iso()}
    await db.question_bank.update_one({**org_scope(member), "id": qid}, {"$set": {**data, "deleted": False, "updated_by": member["id"]},
                                       "$setOnInsert": {"created_at": now_iso(), "created_by": member["id"]}}, upsert=True)
    return data


@router.delete("/question-bank/questions/{qid}", status_code=204)
async def delete_question(qid: str, member: dict = Depends(require_perm("exams.manage"))):
    # Examinations keep their own copy of each question, so removing a bank item never breaks an exam.
    await db.question_bank.update_one({**org_scope(member), "id": qid}, {"$set": {"deleted": True, "deleted_at": now_iso()}})


@router.put("/question-bank/categories/{cid}", response_model=Category)
async def upsert_category(cid: str, body: Category, member: dict = Depends(require_perm("exams.manage"))):
    if body.id != cid:
        raise HTTPException(status_code=400, detail="Category id must match the URL.")
    await db.question_categories.update_one({**org_scope(member), "id": cid}, {"$set": {**body.model_dump(), "deleted": False}}, upsert=True)
    return body


@router.delete("/question-bank/categories/{cid}", status_code=204)
async def delete_category(cid: str, member: dict = Depends(require_perm("exams.manage"))):
    if await db.question_bank.find_one({**org_scope(member), **LIVE, "categoryId": cid}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="Questions still use this category — move or delete them first.")
    await db.question_categories.update_one({**org_scope(member), "id": cid}, {"$set": {"deleted": True}})


# ---------------------------------------------------------------- one-time migration

async def _once(member: dict, flag: str) -> bool:
    res = await db.organizations.update_one({"id": member["org_id"], flag: {"$ne": True}}, {"$set": {flag: True}})
    return bool(res.matched_count)


@router.post("/question-bank/import", response_model=BankOut)
async def import_bank(body: BankOut, member: dict = Depends(require_perm("exams.manage"))):
    if await _once(member, "question_bank_imported"):
        for c in body.categories:
            await db.question_categories.update_one({**org_scope(member), "id": c.id}, {"$setOnInsert": {**c.model_dump(), **org_scope(member)}}, upsert=True)
        for q in body.questions:  # $setOnInsert: existing server records are never overwritten
            await db.question_bank.update_one({**org_scope(member), "id": q.id}, {"$setOnInsert": {**q.model_dump(), **org_scope(member), "created_at": now_iso()}}, upsert=True)
    return await get_bank(member)


@router.post("/exams/import", response_model=List[ExamIn])
async def import_exams(body: ExamImport, request: Request, member: dict = Depends(require_perm("exams.manage", "courses.manage"))):
    if await _once(member, "exams_imported"):
        courses = set(await db.courses.distinct("id", org_scope(member)))
        users = set(await db.users.distinct("id", org_scope(member)))
        exams = {e.id: e for e in body.exams if e.courseId in courses}
        for e in exams.values():
            await db.exams.update_one({**org_scope(member), "id": e.id}, {"$setOnInsert": {**e.model_dump(), **org_scope(member), "created_at": now_iso()}}, upsert=True)
        n = 0
        for a in body.attempts:
            if a.examId in exams and a.userId in users:
                d = {**a.model_dump(exclude={"result", "resultWithheld"}), "status": "Submitted"}
                d["autoScores"] = {q.id: _auto(q.model_dump(), a.answers.get(q.id, [])) for q in exams[a.examId].questions}
                r = await db.exam_attempts.update_one({**org_scope(member), "id": a.id}, {"$setOnInsert": {**d, **org_scope(member), "created_at": now_iso()}}, upsert=True)
                n += 1 if r.upserted_id else 0
        await audit(member, "Examinations imported", "organization", member["org_id"], "", f"{len(exams)} exams, {n} attempts", request)
    return await list_exams(member)
