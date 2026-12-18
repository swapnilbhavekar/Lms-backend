"""Phase 1 models: users, roles, organizations, institutes — mirrored by TS interfaces in
frontend/src/lib/types.ts (AppUser, RoleDef), lib/institutes.ts (Institute) and lib/org.ts."""
from typing import Any, List, Literal, Optional

from pydantic import BaseModel, EmailStr, Field

UserStatus = Literal["Active", "Invited", "Suspended"]


class UserIn(BaseModel):
    id: Optional[str] = Field(default=None, max_length=64)
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    phone: str = Field(default="", max_length=40)
    role: str = Field(min_length=1, max_length=80)
    department: str = Field(default="", max_length=120)
    status: UserStatus = "Active"
    # Honoured only for a Super Admin creating another organization's first admin (audited).
    org_id: Optional[str] = Field(default=None, max_length=64)


class UserUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    email: Optional[EmailStr] = None
    phone: Optional[str] = Field(default=None, max_length=40)
    role: Optional[str] = Field(default=None, min_length=1, max_length=80)
    department: Optional[str] = Field(default=None, max_length=120)
    status: Optional[UserStatus] = None
    courses: Optional[int] = Field(default=None, ge=0)


class ProfileExtra(BaseModel):
    """Learner-only extra profile fields (mirror: frontend lib/me.ts ProfileExtra). Stored on the user's own record."""
    dob: str = Field(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$")
    gender: str = Field(default="", max_length=40)
    qualification: str = Field(default="", max_length=160)
    city: str = Field(default="", max_length=120)
    address: str = Field(default="", max_length=500)
    emergencyContact: str = Field(default="", max_length=160)
    bio: str = Field(default="", max_length=1000)


class ProfileUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=40)
    department: Optional[str] = Field(default=None, max_length=120)
    profileExtra: Optional[ProfileExtra] = None  # learners only (PUT /me)


class UserOut(BaseModel):
    id: str
    name: str
    email: str
    phone: str = ""
    role: str
    department: str = ""
    status: UserStatus
    joined: str = ""
    courses: int = 0
    institute_id: Optional[str] = None


class UserPage(BaseModel):
    items: List[UserOut]
    total: int
    page: int
    size: int


class ImportResult(BaseModel):
    created: List[UserOut]
    skipped: List[dict]


class RoleIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    description: str = Field(default="", max_length=300)
    permissions: List[str] = []


class RoleUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=80)
    description: Optional[str] = Field(default=None, max_length=300)
    permissions: Optional[List[str]] = None


class RoleOut(BaseModel):
    id: str
    name: str
    description: str
    permissions: List[str]
    system: bool


class MeOut(UserOut):
    org_id: str
    org_name: str
    org_type: str
    permissions: List[str]
    profileExtra: Optional[ProfileExtra] = None  # own record only — never in staff user lists (UserOut)


class OrgIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    type: Literal["Corporate", "Training Institute"] = "Training Institute"
    status: Literal["Active", "Inactive"] = "Active"


class OrgUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=160)
    type: Optional[Literal["Corporate", "Training Institute"]] = None
    status: Optional[Literal["Active", "Inactive"]] = None
    # Settings page payload: profile (incl. logo data URL), config, branding, templates, admins.
    settings: Optional[dict[str, Any]] = None


class OrgOut(BaseModel):
    id: str
    name: str
    type: str
    status: str
    settings: dict[str, Any] = {}
    created_at: str = ""
    updated_at: str = ""


class InstituteCourse(BaseModel):
    courseId: str = Field(min_length=1)
    visible: bool = True


class InstituteIn(BaseModel):
    id: Optional[str] = Field(default=None, max_length=64)
    name: str = Field(min_length=2, max_length=160)
    code: str = Field(pattern=r"^[A-Z0-9-]{2,12}$")
    city: str = Field(default="", max_length=120)
    email: str = Field(default="", max_length=200)
    phone: str = Field(default="", max_length=40)
    status: Literal["Active", "Inactive"] = "Active"
    adminUserIds: List[str] = []
    learnerIds: List[str] = []
    courses: List[InstituteCourse] = []
    config: dict[str, Any] = {}


class InstituteOut(InstituteIn):
    id: str
    createdAt: str = ""


class AuditOut(BaseModel):
    id: str
    action: str
    actor_name: str
    target_type: str
    target_id: Optional[str] = None
    target_name: str = ""
    detail: str = ""
    at: str


class AuditPage(BaseModel):
    """GET /api/audit-logs: one newest-first page of the caller's organization activity."""
    items: List[AuditOut]
    total: int
    page: int
    page_size: int
    total_pages: int


class GroupIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=500)
    memberIds: List[str] = Field(default=[], max_length=5000)


class GroupOut(GroupIn):
    id: str
    createdAt: str = ""


class CategoryIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    subcategories: List[str] = Field(default=[], max_length=100)


class CategoryOut(CategoryIn):
    id: str
    courseCount: int = 0


class HistoryEntry(BaseModel):
    at: str
    action: str
    note: Optional[str] = None
    by: Optional[str] = None


class EnrollmentOut(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    userId: str
    targetType: Literal["course", "path"]
    targetId: str
    source: Literal["Manual", "Self", "Bulk", "Group"]
    groupId: Optional[str] = None
    startDate: str
    endDate: str
    state: Literal["Pending", "Approved", "Rejected", "Cancelled", "Completed"]
    progress: int = Field(default=0, ge=0, le=100)
    requestedOn: str
    history: List[HistoryEntry] = []


class EnrollmentCreate(BaseModel):
    userIds: List[str] = Field(min_length=1, max_length=2000)
    targetType: Literal["course", "path"] = "course"
    targetId: str = Field(min_length=1)
    source: Literal["Manual", "Self", "Bulk", "Group"] = "Manual"
    groupId: Optional[str] = None
    startDate: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    endDate: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    approval: bool = False


class EnrollmentUpdate(BaseModel):
    startDate: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    endDate: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    progress: Optional[int] = Field(default=None, ge=0, le=100)


class EnrollmentStatusIn(BaseModel):
    state: Literal["Approved", "Rejected", "Cancelled", "Completed"]
    note: Optional[str] = Field(default=None, max_length=500)


class EnrollmentResult(BaseModel):
    created: List[EnrollmentOut]
    skipped: List[dict]


class PasswordResetOut(BaseModel):
    """Admin-initiated reset: Clerk marked the password for reset (sessions revoked); instructions emailed."""
    status: str  # "sent" | "reset_only" (Clerk accepted, email failed)
    email: str
    sessions_revoked: bool
    emailed: bool
    message: str
