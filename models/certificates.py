"""Phase 7B — certificate templates, per-course rules, issued certificates (mirror: frontend certificateData.ts)."""
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Layout = Literal["Classic", "Modern", "Minimal"]
DATE = r"^\d{4}-\d{2}-\d{2}$"


class TemplateIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str = Field(min_length=1, max_length=120)
    layout: Layout = "Classic"
    orgName: str = Field(min_length=1, max_length=160)
    logo: Optional[str] = Field(default=None, max_length=1_500_000)  # data URL, ≤ ~1 MB image
    primary: str = Field(default="#312e81", max_length=20)
    accent: str = Field(default="#b45309", max_length=20)
    title: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=1000)
    signatory: str = Field(default="", max_length=120)
    signatoryTitle: str = Field(default="", max_length=160)
    customText: Optional[str] = Field(default=None, max_length=300)


class TemplateOut(TemplateIn):
    id: str
    isDefault: bool = False
    updatedAt: str = ""


class RuleIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True
    requireAttendance: bool = False
    requireExams: bool = False
    templateId: str = ""
    validityMonths: int = Field(default=0, ge=0, le=600)  # 0 = no expiry
    allowReissue: bool = False
    minAttendancePercent: int = Field(default=75, ge=0, le=100)


class HistoryEntry(BaseModel):
    at: str
    action: str
    note: Optional[str] = None
    by: Optional[str] = None


class VideoEligibilityOut(BaseModel):
    """Mirrors frontend lib/progress.ts VideoEligibility. percent/eligible None = no measurable video (rule not applicable)."""
    percent: Optional[float] = None
    watchedSec: float = 0
    totalSec: float = 0
    videoCount: int = 0
    eligible: Optional[bool] = None


class CertificateOut(BaseModel):
    id: str
    certId: str
    userId: str
    learnerName: str
    targetType: Literal["course", "path"] = "course"
    targetId: str
    targetName: str
    templateId: str
    issuedAt: str
    expiresAt: str = ""
    revoked: bool = False
    revokeReason: Optional[str] = None
    history: List[HistoryEntry] = Field(default_factory=list)
    template: Optional[TemplateOut] = None  # snapshot used for rendering/download
    videoEligibility: Optional["VideoEligibilityOut"] = None  # learners only: server 95% video rule (None = not computed)


class IssueIn(BaseModel):
    courseId: str
    userId: str
    templateId: str
    issuedAt: str = Field(pattern=DATE)
    expiresAt: str = Field(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$")
    allowDuplicate: bool = False


class RevokeIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class RenewIn(BaseModel):
    expiresAt: str = Field(pattern=DATE)


class EligibleOut(BaseModel):
    key: str
    userId: str
    name: str
    targetType: Literal["course"] = "course"
    targetId: str
    targetName: str
    basis: str


class VerifyOut(BaseModel):
    certId: str
    learnerName: str
    targetName: str
    issuedAt: str
    expiresAt: str = ""
    status: Literal["Active", "Expired", "Revoked"]
    revokeReason: Optional[str] = None
    orgName: str = ""
    template: Optional[TemplateOut] = None


class CertImportIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    templates: List[TemplateOut] = Field(default_factory=list, max_length=200)
    rules: Dict[str, RuleIn] = Field(default_factory=dict)
    certificates: List[CertificateOut] = Field(default_factory=list, max_length=20000)
