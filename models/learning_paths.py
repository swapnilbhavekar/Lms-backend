"""Learning Paths & Programs (mirror: frontend pages/LearningPaths.tsx LearningPath types)."""
from typing import Dict, List, Literal

from pydantic import BaseModel, ConfigDict, Field

PathStatus = Literal["Draft", "Active", "Archived"]
CourseProgress = Literal["Pending", "In progress", "Completed"]
CompletionRule = Literal["all-mandatory", "all-courses", "mandatory-plus-optional"]
DATE = r"^\d{4}-\d{2}-\d{2}$"


class PathCourse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    courseId: str
    mandatory: bool = True
    prerequisiteIds: List[str] = Field(default_factory=list)


class PathEnrollment(BaseModel):
    model_config = ConfigDict(extra="ignore")
    userId: str
    enrolledOn: str = Field(pattern=DATE)
    progress: Dict[str, CourseProgress] = Field(default_factory=dict)


class PathIn(BaseModel):
    """Everything the admin page edits on a path (enrollments have their own endpoints)."""
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=3, max_length=160)
    description: str = Field(min_length=1, max_length=2000)
    thumbnail: str = Field(default="", max_length=1000)
    status: PathStatus = "Draft"
    startDate: str = Field(pattern=DATE)
    endDate: str = Field(pattern=DATE)
    courses: List[PathCourse] = Field(default_factory=list, max_length=200)
    rule: CompletionRule = "all-mandatory"
    minOptional: int = Field(default=0, ge=0, le=200)
    certificateEnabled: bool = True
    certificateTitle: str = Field(default="", max_length=160)


class PathOut(PathIn):
    id: str
    enrollments: List[PathEnrollment] = Field(default_factory=list)


class PathEnrollIn(BaseModel):
    userId: str


class PathProgressIn(BaseModel):
    courseId: str
    value: CourseProgress


class PathImportIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    paths: List[PathOut] = Field(default_factory=list, max_length=500)
