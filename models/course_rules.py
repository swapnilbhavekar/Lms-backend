"""Attendance rules + session attendance notes, and per-course enrollment settings (mirror: pages/Attendance.tsx, pages/Enrollments.tsx)."""
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class AttendanceRuleIn(BaseModel):
    threshold: int = Field(ge=0, le=100)


class Correction(BaseModel):
    at: str = Field(max_length=40)
    userId: str = Field(max_length=80)
    to: str = Field(max_length=20)
    by: str = Field(default="", max_length=160)
    reason: Optional[str] = Field(default=None, max_length=500)
    # "from" is a Python keyword; aliased so the JSON field stays `from`
    from_: str = Field(default="", alias="from", max_length=20)
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class SessionMeta(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: Literal["Draft", "Submitted"] = "Draft"
    submittedAt: Optional[str] = None
    submittedBy: Optional[str] = None
    corrections: List[Correction] = Field(default_factory=list, max_length=2000)


class AttendanceSettingsOut(BaseModel):
    rules: Dict[str, int] = Field(default_factory=dict)     # courseId → threshold %
    meta: Dict[str, SessionMeta] = Field(default_factory=dict)  # sessionId → submission + correction log


class AttendanceImportIn(BaseModel):
    rules: Dict[str, int] = Field(default_factory=dict)
    meta: Dict[str, SessionMeta] = Field(default_factory=dict)


class EnrollSettings(BaseModel):
    selfEnroll: bool = False
    approval: bool = False


class EnrollSettingsImportIn(BaseModel):
    settings: Dict[str, EnrollSettings] = Field(default_factory=dict)


class AttendanceRequirementOut(BaseModel):
    """Learner-safe view of a course's attendance requirement (course rule, not the certificate rule)."""
    courseId: str
    threshold: int
